# Module 5 — Automated LaTeX Agent

Design spec. Status: approved design, not yet implemented.

The agent reads a project, edits its files, compiles, reads the log, and
iterates until the document builds clean or a ceiling stops it. Every run is
isolated, fully logged, bounded, and reversible.

## 1. Scope

In scope for v1:

- A new `src/agent/` package in the backend and a second worker process.
- Five tools: `list_files`, `read_file`, `write_file`, `compile`, `read_log`.
- Two modes: auto-approval (apply at the end without asking) and manual
  review (hold the edits, user accepts or rejects).
- Append-only per-node transcript, which is the system of record.
- Undo for an accepted run.
- Cost and token telemetry per step.

Out of scope for v1, deliberately:

- Deleting, moving, or renaming files. The agent may only update an existing
  file or create a new one. Delete and rename need a different undo story and
  nothing in the first use case requires them.
- Per-file or per-hunk approval. Manual review accepts or rejects the whole
  run. Partial accept is a UI problem on top of the same overlay table and can
  come later without a schema change.
- Google Scholar and any other network tool. The registry is built so adding
  one is a module plus a registration line, but none ship in v1.
- Multi-agent or sub-agent delegation. One graph, one loop.

## 2. Why a worker, not a request handler

This mirrors a decision the project already made for compilation
(`docs/decisions/0011-postgres-as-the-compile-queue.md`). An agent run is minutes of
wall-clock with dozens of model calls; it cannot live inside an HTTP request.

```
POST /projects/{id}/agent/tasks   ->  agent_tasks row, status=queued
                                        |
       agent worker claims it  <---------
                                        |
            LangGraph loop runs  --------+
              writes -> agent_file_edits (overlay, not the project)
              compiles -> compile_jobs row, carrying agent_task_id
              every node -> agent_steps row
                                        |
            auto mode    -> apply overlay, status=completed
            manual mode  -> status=awaiting_review, wait for the user
```

The agent never writes to `file_snapshots` directly during a run. It writes to
an overlay table. The overlay is applied — as ordinary snapshots, through the
existing `create_file_snapshot` path — only on accept. That single property is
what makes a run abortable at any point with zero cleanup.

The worker runs as its own process, `python -m src.agent.worker`, alongside the
compile worker. It shares the database with the API, same as the compile
worker, with the same caveat documented in `CLAUDE.md`.

## 3. Data model

Three tables, one Alembic revision.

### 3.1 `agent_tasks`

One row per run. Holds the request, the mode, the ceilings, and the running
totals.

| Column | Type | Note |
|---|---|---|
| `id` | serial pk | |
| `project_id` | fk projects, cascade | |
| `user_id` | fk users, cascade | who asked; ceilings are per user |
| `prompt` | text | the user's instruction |
| `mode` | varchar(20) | `auto` or `review` |
| `status` | varchar(20) | see below |
| `claimed_by` | varchar(128) null | worker id |
| `lease_expires_at` | timestamptz null | see §6 |
| `max_iterations` | int | snapshotted at submit |
| `max_compiles` | int | snapshotted at submit |
| `max_tokens` | int | snapshotted at submit |
| `deadline_at` | timestamptz | submit time + wall-clock ceiling |
| `iterations_used` | int default 0 | |
| `compiles_used` | int default 0 | |
| `input_tokens` | int default 0 | |
| `output_tokens` | int default 0 | |
| `cost_microdollars` | int default 0 | integer; floats do not belong in money |
| `halt_reason` | varchar(500) null | why it stopped, in one sentence |
| `summary` | text null | the agent's closing report |
| `created_at`, `started_at`, `finished_at` | timestamptz | |

Statuses: `queued`, `running`, `awaiting_review`, `completed`, `rejected`,
`failed`, `cancelled`. Terminal: `completed`, `rejected`, `failed`,
`cancelled`.

Ceilings are snapshotted onto the row rather than read from `Settings` in the
loop, so the limits a run was started under cannot change underneath it, and so
the limits are visible in the transcript afterwards.

One active task per project, enforced in the database:

```sql
CREATE UNIQUE INDEX uq_agent_tasks_active_project
  ON agent_tasks (project_id)
  WHERE status IN ('queued', 'running', 'awaiting_review');
```

A second submit while one is open returns 409. This is the isolation guarantee
with teeth: not "the UI prevents it" but "the database refuses it".

Plus `idx_agent_tasks_status_created` for claiming, and
`idx_agent_tasks_project_created` for listing.

### 3.2 `agent_steps`

Append-only. One row per graph node execution. This is the system of record for
what a run did; LangSmith is a development convenience on top of it.

| Column | Type | Note |
|---|---|---|
| `id` | serial pk | |
| `task_id` | fk agent_tasks, cascade | |
| `seq` | int | monotonic within a task; `(task_id, seq)` unique |
| `node` | varchar(64) | `plan`, `act`, `observe`, `decide`, `finalise` |
| `iteration` | int | which loop pass |
| `tool_name` | varchar(64) null | set on tool nodes |
| `tool_input` | jsonb null | redacted of file bodies over a size cap |
| `tool_output` | jsonb null | same |
| `message` | text null | model text for this step |
| `input_tokens`, `output_tokens` | int null | |
| `cost_microdollars` | int null | |
| `duration_ms` | int null | |
| `error` | text null | |
| `created_at` | timestamptz | |

Nothing in this table is ever updated or deleted. A failed step is a row with
`error` set, not a missing row. File bodies are truncated with a marker rather
than stored whole, because a 200 KB `write_file` input repeated across forty
steps is eight megabytes of transcript nobody reads.

### 3.3 `agent_file_edits`

The overlay. Pending edits live here, never in the project, until accepted.

| Column | Type | Note |
|---|---|---|
| `id` | serial pk | |
| `task_id` | fk agent_tasks, cascade | isolation key |
| `file_entry_id` | fk file_entries, set null | null for a created file |
| `path` | varchar(1024) | the path the agent named |
| `op` | varchar(16) | `update` or `create` |
| `content` | text | full file content, not a diff |
| `base_snapshot_id` | fk file_snapshots null | what the agent read before writing |
| `base_version` | int null | the version it believed it was editing |
| `applied_snapshot_id` | fk file_snapshots null | set on accept; the undo handle |
| `created_at`, `applied_at` | timestamptz | |

`(task_id, path)` is unique — a second write to the same path replaces the row.
The overlay holds the agent's final intent per file, not its edit history; the
history is in `agent_steps`.

Full content, not diffs, matching ADR 0007. Diffs would need a three-way merge
on accept, which is exactly the complexity this avoids.

## 4. Tools

`src/agent/tools.py` is a registry, not a hardcoded list. Each tool is a
descriptor:

```python
@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    schema: type[BaseModel]       # pydantic, becomes the JSON schema
    run: Callable                 # (ctx, args) -> dict
    counts_against: tuple[str, ...]   # ("iterations",) or ("compiles",)
    mutates_overlay: bool
    network: bool                 # gate; v1 tools are all False
```

`REGISTRY: dict[str, ToolSpec]`, and a `register()` that appends. The graph
builds its tool list from the registry, so adding Google Scholar later is one
module plus one `register()` call, and the ceiling accounting, logging, and
network gate apply to it for free without touching the graph.

`ctx` carries `task_id`, `project_id`, `user_id`, and a session factory. A tool
never receives a long-lived session; it opens and closes its own, because a
compile tool blocks for tens of seconds and must not hold a pooled connection
while it does.

The five v1 tools:

- **`list_files`** — the project's file tree. Reads `list_project_files`. Paths
  and sizes only, no content.
- **`read_file(path)`** — the content the agent should see, which is the overlay
  row if one exists for this task, otherwise the latest snapshot. Without the
  overlay read-through, the agent would write a file, read it back, and see its
  own edit missing.
- **`write_file(path, content)`** — upserts an `agent_file_edits` row. Records
  `base_snapshot_id` and `base_version` from what `read_file` last returned for
  that path. Refuses a path outside the project, a path that normalises outside
  the project root, and content over a size cap.
- **`compile()`** — inserts a `compile_jobs` row carrying `agent_task_id`, waits
  for it to settle, returns status, error count, and duration. Materialises from
  the overlay: snapshot content for every file, with overlay rows substituted.
  Counts against `compiles`, not `iterations`.
- **`read_log(limit)`** — the parsed diagnostics from the last compile, through
  the existing `parse_log`. Ranked and deduplicated, top `limit` only. The agent
  reads diagnostics, never the raw log, because a raw log is mostly noise and
  the parser already knows which lines matter.

`compile_jobs` grows one nullable column, `agent_task_id`, so an agent compile
is traceable to its run and so the UI can tell an agent build from a user one.

## 5. The graph

```
         ┌──────┐
         │ plan │  model call: what to do next, given the transcript
         └───┬──┘
             │ tool_calls?
       ┌─────┴─────┐
      yes          no
       │            │
    ┌──▼──┐    ┌────▼─────┐
    │ act │    │ finalise │  write summary, set terminal status
    └──┬──┘    └──────────┘
       │ run tools, append steps
    ┌──▼──────┐
    │ observe │  increment counters, check ceilings and progress
    └──┬──────┘
       │ continue?
       └──> plan   (or finalise, if a brake fired)
```

Four nodes. `plan` is the only model call. `act` runs the requested tools.
`observe` is pure bookkeeping and the only place a brake can fire. `finalise`
writes the summary and the terminal status.

Model: `claude-opus-5`, with `thinking: {"type": "adaptive"}`. This is the
default for this project and is not a cost decision to make on the user's
behalf. Pricing for the telemetry column: $5 per million input tokens, $25 per
million output. Those two numbers live in one place in `Settings` so a price
change is a config edit.

Compaction is on (`compact-2026-01-12`), because a forty-iteration run with
file contents in the transcript will approach the context window, and the
response `content` must be appended whole for the compaction blocks to survive.

## 6. Isolation

Four mechanisms, none of them "the code is careful":

1. **Overlay keyed by task.** Every pending edit carries `task_id`. There is no
   query in the system that reads another task's overlay.
2. **One active task per project**, by partial unique index (§3.1). Two agents
   cannot be mid-flight on the same project, so they cannot interleave edits.
3. **Per-task compile work directory.** `Settings.compile_work_dir` is per
   project today, deliberately, because a surviving `.aux` makes a rebuild ~7s
   instead of ~36s. Agent compiles get `work/agent-<task_id>/` instead. A run
   pays the cold-build cost once and then warms its own directory; two runs
   never share `.aux`. The directory is removed when the task reaches a terminal
   status.
4. **`FOR UPDATE SKIP LOCKED` on claim**, exactly as `claim_next_job` does, so
   running two agent workers is safe and neither double-claims.

## 7. Long-running tasks

A run may take many minutes. It has to survive a worker restart without
starting over, and a worker crash without wedging the project.

**Checkpointing.** LangGraph's `PostgresSaver`, pointed at the same database,
with `thread_id = str(task_id)`. `checkpointer.setup()` runs once at worker
startup to create its tables. A worker killed at iteration 14 restarts, claims
the same task, and resumes at iteration 14 rather than re-running fourteen
iterations of model calls and compiles. The counters in `agent_tasks` are
authoritative and already persisted, so the ceilings resume correctly too.

**Leases.** Claiming sets `claimed_by` and `lease_expires_at = now +
lease_seconds`. Each node refreshes the lease. The claim query treats a task as
claimable when it is `queued`, or when it is `running` with an expired lease.
A worker that dies mid-run therefore releases its task automatically, and a
project is never permanently blocked by a dead process. A re-claimed task
resumes from its checkpoint, which is what makes reclaiming safe rather than
destructive.

**Wall-clock ceiling.** `deadline_at` is set at submit. `observe` checks it
every pass. This is separate from the iteration ceiling because a run can be
slow without being long: twelve cold compiles is minutes with a low iteration
count.

## 8. Loop prevention

Four independent brakes. Any one of them ends the run with a `halt_reason` the
user can read.

1. **`recursion_limit`** on graph invocation, set to roughly `max_iterations * 3`
   (plan, act, observe per pass). `GraphRecursionError` is caught and turned
   into `halt_reason = "structural step limit reached"`. This is the backstop
   that catches a graph bug, not a run that merely ran long.

2. **Hard ceilings**, checked in `observe` against the counters on the task row:
   max iterations, max compiles, max total tokens, wall-clock deadline. On the
   row and not in memory, so a resumed run cannot reset them.

3. **No-progress detection.** Two cheap signals:
   - Identical diagnostic signature across N consecutive compiles. The
     signature is a hash of the ranked `(file, line, message)` tuples from
     `parse_log`. Three identical signatures means the agent is editing without
     changing the outcome. Default N = 3.
   - Same content written to the same path twice in a row. A hash of
     `(path, content)` compared against the previous `write_file` step for that
     path in `agent_steps` — not against the overlay, which only holds the
     latest intent per file and has already forgotten the earlier write. This
     is the tight loop where the agent writes, compiles, sees the same error,
     and writes the same thing again.

4. **Token ceiling with real accounting.** `max_tokens` is only a brake if the
   tokens are actually counted, which is why per-step `input_tokens`,
   `output_tokens`, and `cost_microdollars` are recorded rather than estimated.
   This also satisfies roadmap item 2.6, which calls cost telemetry
   non-optional.

A brake is not a failure. A run that hits a ceiling with useful edits in the
overlay goes to `awaiting_review` (review mode) or applies what it has (auto
mode) with the `halt_reason` recorded, rather than throwing the work away.

## 9. Reversibility

The requirement is that every agent action is reversible without corrupting
data. Three layers deliver it.

**Before accept: nothing to reverse.** The project is untouched. Cancel,
reject, crash, ceiling — in all four cases the overlay rows are the only
residue, and they are deleted or left attached to a terminal task. This is the
main reason for the overlay design.

**At accept: a staleness guard.** Between the agent reading a file and the user
accepting, a human may have edited the same file in the editor. For each
overlay row, accept compares `base_version` against the file's current latest
snapshot version. Any mismatch aborts the whole accept, changes nothing, and
returns a 409 naming the files that moved. Last-write-wins here would silently
destroy a user's edit, which is precisely the data corruption the requirement
forbids.

Accept is one transaction: write every snapshot, record each
`applied_snapshot_id`, set the task `completed`. Partial application is not a
reachable state.

**After accept: undo.** Each applied row knows its `applied_snapshot_id`, and
therefore the snapshot that preceded it. Undo writes *new* snapshots restoring
the previous content — it does not delete anything. The snapshot table stays
append-only, so the undo is itself undoable, and the history shows what actually
happened rather than pretending the run never did. A created file is reverted by
deleting the file entry instead, which is safe because the run created it and no
content preceded it — there is nothing to restore it to.

Undo is offered while the applied snapshots are still the latest for their
files. Once a human edits one of them, the undo button is gone and the user is
pointed at version history, because restoring then would discard their work.

## 10. Observability

Two layers, with clearly different jobs.

**`agent_steps` is the system of record.** It is in the project's own database,
it never leaves the machine, it is append-only, and the UI reads it. Every node
execution produces a row. A run can be reconstructed completely from this table
with no external service.

**LangSmith is for development only.** Enabled entirely by environment
variables, off by default, and never required: `LANGSMITH_TRACING`,
`LANGSMITH_API_KEY`, `LANGSMITH_PROJECT`. The caveat that matters and goes in
the docs: **enabling it sends prompts, file contents, and model output to an
external service.** `LANGSMITH_HIDE_INPUTS` / `LANGSMITH_HIDE_OUTPUTS` reduce
that, and `LANGSMITH_ENDPOINT` can point at a self-hosted instance, but the
honest default for a deployment holding other people's documents is off. The
code must not depend on it: if the variables are unset, nothing about the run
changes.

## 11. API surface

All under the existing `/projects/{project_id}` prefix, all returning
`{success, message, data}` through `ApiResponseBuilder`, all 404-ing for another
user's project per ADR 0003.

| Method | Path | Purpose |
|---|---|---|
| POST | `/agent/tasks` | submit; 409 if one is active |
| GET | `/agent/tasks` | list, newest first |
| GET | `/agent/tasks/{task_id}` | one task with counters and halt reason |
| GET | `/agent/tasks/{task_id}/steps` | transcript, paginated |
| GET | `/agent/tasks/{task_id}/diff` | overlay rows with before/after content |
| POST | `/agent/tasks/{task_id}/accept` | apply overlay; 409 on staleness |
| POST | `/agent/tasks/{task_id}/reject` | discard overlay |
| POST | `/agent/tasks/{task_id}/cancel` | stop a running task |
| POST | `/agent/tasks/{task_id}/undo` | revert an accepted run |

Cancel sets `status=cancelled`; `observe` sees it on its next pass and halts.
Nothing is killed mid-tool, so a compile in flight finishes and is discarded
rather than leaving a half-written container. Partial work survives in the
overlay, which satisfies roadmap item 2.4.

The frontend polls, as it already does for compiles. Streaming the transcript is
a later change at one call site and buys nothing in v1.

Routers stay thin. Everything above is a call into `src/agent/service.py`.

## 12. Configuration

New `Settings` fields, all with defaults, all overridable by environment:

```
ANTHROPIC_API_KEY              (required for the agent worker only)
AGENT_MODEL                    default claude-opus-5
AGENT_INPUT_COST_PER_MTOK      default 5.00
AGENT_OUTPUT_COST_PER_MTOK     default 25.00
AGENT_MAX_ITERATIONS           default 25
AGENT_MAX_COMPILES             default 20
AGENT_MAX_TOKENS               default 2_000_000
AGENT_MAX_WALL_SECONDS         default 1800
AGENT_NO_PROGRESS_LIMIT        default 3
AGENT_LEASE_SECONDS            default 120
AGENT_POLL_SECONDS             default 2.0
AGENT_MAX_FILE_BYTES           default 1_048_576
AGENT_STEP_PAYLOAD_MAX_BYTES   default 8192
AGENT_DEFAULT_MODE             default review
```

No bare `os.getenv` outside the `__main__` entrypoint, per `CLAUDE.md`.
`AGENT_MAX_COMPILES` defaults to 20, which is the order of magnitude
`docs/product/ai-agent-vision.md` §8 has in mind when it says an agent session
gets a compile budget.

The default mode is `review`. An agent that silently rewrites a thesis is not a
good first impression; auto-approval is a choice the user makes.

## 13. Frontend

The agent panel already exists as a shell in the editor workspace
(`ui-agent-panel.jpg` in the FYP figures). Wiring it up, per roadmap 2.7:

- A prompt box and a mode toggle.
- A live step list while the task runs: node, tool, one-line summary, duration.
- Running totals: iterations, compiles, cost.
- A cancel button.
- On `awaiting_review`, a diff view per file with accept and reject.
- After accept, an undo affordance while it is still valid.

State in `app/<route>/use-<route>-hook.ts`, colours from the semantic tokens in
`globals.css`, calls through `lib/http/client.ts` on relative paths. No new
component conventions; the existing skills in `.claude/skills/` cover it.

## 14. Testing

Backend (`cd backend && pytest`):

- Tool unit tests: path traversal refused, oversized content refused,
  `read_file` returns the overlay not the snapshot.
- Ceiling tests: a stub model that never stops, asserted to halt on each of the
  four brakes with the right `halt_reason`.
- No-progress tests: identical diagnostics three times halts; identical write
  twice halts.
- Isolation: a second submit on an active project returns 409; two overlays on
  different tasks do not see each other.
- Accept: staleness mismatch aborts the whole accept and changes nothing.
- Undo: content restored, snapshot table still append-only, undo unavailable
  after a human edit.
- Resume: a task interrupted mid-run resumes from its checkpoint rather than
  re-running earlier iterations.

Frontend: `tests/unit/agent/` for the state reducer,
`tests/e2e/agent/` tagged `@backend` for the submit → review → accept flow with
`proof` screenshots, per `frontend/tests/README.md`.

The model is stubbed in every backend test. Nothing in CI calls the real API.

## 15. Build order

Each step ends with a working system and its own commit or small series of
commits, per the project's commit discipline.

1. **Migration and models.** Three tables, the partial unique index, and
   `compile_jobs.agent_task_id`. Nothing uses them yet.
2. **Tool registry and the three read-only tools.** `list_files`, `read_file`,
   `write_file`, with the overlay read-through. Unit tested without any model.
3. **Compile integration.** `compile` and `read_log`, per-task work directory,
   `agent_task_id` threading. Still no model.
4. **The graph.** `plan`/`act`/`observe`/`finalise`, step logging, token and
   cost accounting, against a stubbed model.
5. **The brakes.** Ceilings, `recursion_limit` handling, no-progress detection.
   Tested with a stub model that refuses to stop.
6. **The worker.** Claim with skip-locked, leases, checkpointer, resume.
7. **The API.** Nine endpoints, accept with the staleness guard, undo.
8. **The panel.** Frontend wiring and e2e.
9. **LangSmith.** Env-var only, off by default, documented with the privacy
   caveat.

Steps 1–3 need no API key and no model. If anything in this spec is wrong, it is
most likely in 4–6, and the first three steps are useful regardless.

## 16. Open questions

None blocking. Two things to revisit after the first real runs:

- Whether `AGENT_MAX_ITERATIONS` of 25 is generous or stingy in practice. It is
  a config value; measure before changing it.
- Whether per-file accept is wanted. The overlay is already per-file, so it is
  a UI change rather than a schema change.
