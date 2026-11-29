# Module 5 — Automated LaTeX Agent

Design spec. Status: design revised against the review findings
(`2026-11-29-automated-agent-review-findings.md`, Group B applied). Not yet
implemented.

The agent reads a project, edits its files, compiles, reads the log, and
iterates until the document builds clean or a ceiling stops it. Every run is
isolated, fully logged, bounded, and reversible.

## 1. Scope

In scope for v1:

- A new `src/agent/` package in the backend and a second worker process.
- Six tools: `list_files`, `read_file`, `edit_file`, `write_file`, `compile`,
  `read_log`.
- Two modes: auto-approval (apply at the end without asking) and manual
  review (hold the edits, user accepts or rejects).
- Accept per file or all at once.
- Append-only per-node transcript, which is the system of record.
- Undo for an accepted run.
- Cost and token telemetry per step.

Out of scope for v1, deliberately:

- Deleting, moving, or renaming files. The agent may only edit an existing
  file or create a new one. Delete and rename need a different undo story and
  nothing in the first use case requires them.
- Per-hunk approval. Accept is per file, which is the granularity the overlay
  already has. Splitting a single file's edits further is a UI change on top of
  the same table.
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
              edits   -> agent_file_edits (overlay, not the project)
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

**It must not run on a host with access to the Docker socket.** Because the
agent enqueues a `compile_jobs` row rather than shelling out to `compile.sh`,
the process holding `ANTHROPIC_API_KEY` never needs Docker. That is a security
property, not an implementation detail: `compile/compile.sh` already warns that
anything in the compile container's environment can be read back out through
`\input{/proc/self/environ}` and into the log. Keep the key out of that blast
radius by keeping the two workers separate.

## 3. Data model

Three tables of our own, plus LangGraph's four checkpoint tables, in one
Alembic revision. The checkpoint tables are ours to declare for the reason in
§7: `checkpointer.setup()` would otherwise run a second migration system inside
our database.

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
| `lease_epoch` | int default 0 | fencing token; see §7 |
| `lease_expires_at` | timestamptz null | liveness, not expected duration |
| `max_iterations` | int | snapshotted at submit |
| `max_compiles` | int | snapshotted at submit |
| `max_tokens` | int | snapshotted at submit |
| `deadline_at` | timestamptz | submit time + wall-clock ceiling |
| `iterations_used` | int default 0 | |
| `compiles_used` | int default 0 | |
| `input_tokens` | int default 0 | uncached input only |
| `cache_creation_tokens` | int default 0 | bills at 1.25x |
| `cache_read_tokens` | int default 0 | bills at 0.1x |
| `output_tokens` | int default 0 | |
| `cost_microdollars` | int default 0 | integer; floats do not belong in money |
| `halt_reason` | varchar(500) null | why it stopped, in one sentence |
| `summary` | text null | the agent's closing report |
| `created_at`, `started_at`, `finished_at` | timestamptz | |

Statuses: `queued`, `running`, `awaiting_review`, `completed`, `rejected`,
`failed`, `cancelled`. Terminal: `completed`, `rejected`, `failed`,
`cancelled`.

Four token counters, not two. `input_tokens` from the API is the **uncached
remainder only** — total prompt is `input_tokens + cache_creation_input_tokens +
cache_read_input_tokens`, at 1x, 1.25x and 0.1x respectively. Compaction is on
(§5), so a long run is mostly cache reads; metering on `input_tokens` alone
overstates the cached portion by roughly 10x, which makes both the cost column
and the token ceiling fiction.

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
| `node` | varchar(64) | `plan`, `act`, `observe`, `finalise` |
| `iteration` | int | which loop pass |
| `tool_name` | varchar(64) null | set on `act` |
| `tool_args_sha256` | char(64) null | with `iteration`, the idempotency key |
| `tool_input` | jsonb null | redacted of file bodies over a size cap |
| `tool_output` | jsonb null | same |
| `message` | text null | model text for this step |
| `input_tokens`, `cache_creation_tokens`, `cache_read_tokens`, `output_tokens` | int null | |
| `cost_microdollars` | int null | |
| `duration_ms` | int null | |
| `error` | text null | |
| `created_at` | timestamptz | |

Nothing in this table is ever updated or deleted. A failed step is a row with
`error` set, not a missing row. File bodies are truncated with a marker rather
than stored whole, because a 200 KB edit payload repeated across forty steps is
eight megabytes of transcript nobody reads.

**`(task_id, seq)` is the idempotency key, and that is load-bearing, not
housekeeping.** LangGraph re-executes an incomplete node from the top on resume
— so the unique constraint is what makes a replayed step a no-op instead of a
second row. Counters on `agent_tasks` are incremented in the *same transaction*
as the step insert, or a crash between the two lets a resumed run reset its own
ceilings.

**The read set is derived from this table**, not stored separately. A
`read_file` step records `(path, version, content_sha256)` in `tool_output`, so
the set of files a run's reasoning depended on is a query rather than a fourth
table.

### 3.3 `agent_file_edits`

The overlay. Pending edits live here, never in the project, until accepted.

| Column | Type | Note |
|---|---|---|
| `id` | serial pk | |
| `task_id` | fk agent_tasks, cascade | isolation key |
| `lease_epoch` | int | the epoch that wrote this; see §7 |
| `file_entry_id` | fk file_entries, set null | null for a created file |
| `path` | varchar(1024) | the path the agent named |
| `op` | varchar(16) | `edit` or `create` |
| `edits` | jsonb null | for `edit`: the ordered replacements |
| `content` | text null | for `create`: the whole new file |
| `preview_content` | text | the result as the agent saw it |
| `base_snapshot_id` | fk file_snapshots null | what it read before editing |
| `base_content_sha256` | char(64) null | cheap equality check at accept |
| `applied_snapshot_id` | fk file_snapshots null | set on accept; the undo handle |
| `status` | varchar(16) | `pending`, `applied`, `conflicted`, `rejected` |
| `created_at`, `applied_at` | timestamptz | |

`(task_id, path)` is unique. A second edit to the same path appends to `edits`
rather than replacing the row, because the operations have to compose — the
agent's second edit was written against the result of its first.

**`edits` stores the operations, not just the result, and that is what makes the
conflict policy work.** See §9: re-applying a string replacement to current
content succeeds regardless of what changed elsewhere in the file, which a
stored full-content blob cannot do. `preview_content` is kept alongside so the
review UI has a diff without replaying anything, and so accept can tell the
user when the applied result differs from what they reviewed.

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

`ctx` carries `task_id`, `project_id`, `user_id`, `lease_epoch`, and a session
factory. A tool never receives a long-lived session; it opens and closes its
own, because the compile tool blocks for minutes and must not hold a pooled
connection while it does.

The six v1 tools:

- **`list_files`** — the project's file tree. Reads `list_project_files`. Paths
  and sizes only, no content.
- **`read_file(path)`** — the content the agent should see, which is the
  overlay's `preview_content` if a row exists for this task, otherwise the
  latest snapshot. Without the overlay read-through, the agent would edit a
  file, read it back, and see its own change missing. Records
  `(path, version, content_sha256)` in the step's `tool_output` — that is the
  read set of §3.2.
- **`edit_file(path, old_string, new_string, replace_all=False)`** — the primary
  write. Appends the replacement to the overlay row's `edits` and recomputes
  `preview_content`. **Refuses when `old_string` matches zero times or more than
  once** (unless `replace_all`), which forces the agent to include enough
  surrounding context to be unambiguous.

  This is the single highest-value change over sending whole files. It is fewer
  tokens per write; it produces a reviewable diff rather than a wall of text;
  and the exact-and-unique match requirement *is* the staleness check, on
  content rather than on a version number. Claude Code's edit primitive works
  this way for the same three reasons.
- **`write_file(path, content)`** — new files and genuine whole-document
  rewrites only. Refuses a path outside the project, a path that normalises
  outside the project root, a name the toolchain executes
  (`is_executed_by_toolchain`, added for the compile path), and content over a
  size cap.
- **`compile()`** — inserts a `compile_jobs` row carrying `agent_task_id`, waits
  for it to settle, returns status, error count, and duration. Counts against
  `compiles`, not `iterations`. Refreshes the task lease while it waits (§7).
  Passes `--halt-on-error`, which `compile.sh` already supports for exactly this
  caller.
- **`read_log(limit)`** — the parsed diagnostics from the **last compile of this
  task**, through the existing `parse_log`. Scoped by `agent_task_id`, or the
  agent reads a human's compile. Ranked and deduplicated, top `limit` only.

  The agent never sees the raw log, and that is a security decision as much as a
  token one: `\typeout`, `\message`, `\GenericWarning` and `\PackageError` put
  attacker-chosen text verbatim into `main.log`, and the log is one of two
  untrusted channels feeding the model (§10). Parsed records are a narrower
  channel than raw text.

`compile_jobs` grows one nullable column, `agent_task_id`, so an agent compile
is traceable to its run and so the UI can tell an agent build from a user one.

### 4.1 Overlay-aware materialisation

**This is build step 1, and the rest of the agent is worthless without it.**

`materialise_project` writes the project's *current* files into the work
directory. The overlay is a database table, not a filesystem. So without a
change here the agent compiles project state that does not include its own
edits — it would "fix" errors its own edits already fixed, and miss the ones
they introduced. The loop's only real feedback signal would be noise.

The change is small and lands in one branch of `materialise_project`
(`src/compiles/service.py`, not `shared/project_files.py` — the tree *walk* is
shared, the materialisation is not). That function has two branches per entry:

```python
if entry.file_url:                              # S3 asset, bytes
    data = fetch_uploaded_bytes(entry.file_url, settings)
else:                                           # text, from snapshots
    snapshot = get_latest_file_snapshot(session, entry.id)
    content = "" if snapshot is None else snapshot.content
```

`materialise_project` grows an optional `content_resolver(entry) -> str | None`
parameter. It is consulted in the `else` branch only; `None` means "no opinion,
use the latest snapshot", which is the default and keeps today's behaviour
byte-for-byte. The agent passes a resolver returning overlay `preview_content`
when a row exists for its task.

Two things fall out of hooking only that branch. The existing
rewrite-only-if-changed check must stay, because an unchanged mtime is what
stops latexmk redoing finished work. And **S3-backed assets are excluded for
free**: they never reach the resolver, which is exactly the restriction the
overlay needs anyway, since a `file_url` entry has no snapshot to record as a
base.

An injected callable rather than the compile worker querying `agent_file_edits`
directly: `compiles` is the older module and must not learn about `agent`.

## 5. The graph

```
         ┌──────┐
         │ plan │  model call: what to do next, given the transcript
         └───┬──┘
             │ pending tool calls?
       ┌─────┴─────┐
      yes          no
       │            │
    ┌──▼──┐    ┌────▼─────┐
    │ act │    │ finalise │  write summary, set terminal status
    └──┬──┘    └──────────┘
       │ runs EXACTLY ONE tool call, appends one step
       │
       ├── more pending? ──> act   (no model call)
       │
    ┌──▼──────┐
    │ observe │  counters, ceilings, progress, cancellation
    └──┬──────┘
       │ continue?
       └──> plan   (or finalise, if a brake fired)
```

Four nodes. `plan` is the only model call. `observe` is pure bookkeeping and the
only place a brake can fire. `finalise` writes the summary and the terminal
status.

**`act` executes exactly one tool call per node execution.** When the model
requests several, the remainder stay in state as `pending_tool_calls` and the
graph loops back into `act` without another model call.

This is not stylistic. LangGraph re-executes an incomplete node **from the
top**, discarding local variables — so a node that ran three tools and died on
the fourth re-runs all four on resume. The canonical bug report is exactly that
shape: an auto-executing tool co-located with a gated one, resumed, and the
first tool runs twice with nothing in the transcript to show it. The maintainers
closed the general case as *not planned* with the explanation that side effects
need idempotency keys, so one effect per node plus the `(task_id, seq)` key of
§3.2 is the whole defence. For the same reason, never co-locate a tool call with
an interrupt.

`edit_file` and `write_file` are idempotent on replay — they upsert. `compile`
is not, so before enqueuing, `act` checks whether a step with the same
`(iteration, tool_args_sha256)` already recorded a compile, and returns that
result instead of starting a second one.

Model: `claude-opus-5`, with `thinking: {"type": "adaptive"}`. This is the
default for this project and is not a cost decision to make on the user's
behalf. Pricing for the telemetry columns lives in one place in `Settings`
(§12), so a price change is a config edit.

`stop_reason == "refusal"` is handled explicitly: Opus 5 can decline with HTTP
200 and empty or partial content, so reading `content[0]` unconditionally
breaks. A refusal halts the run with a readable `halt_reason`.

Compaction is on (`compact-2026-01-12`), because a forty-iteration run with file
contents in the transcript will approach the context window. `response.content`
must be appended **whole** for the compaction blocks to survive — worth its own
test, because getting it wrong silently loses compaction state rather than
erroring.

Prompt caching needs an intermediate `cache_control` breakpoint roughly every
15 content blocks. Each breakpoint walks back at most 20 blocks to find a prior
entry, with a maximum of 4 per request, so a turn appending many
`tool_use`/`tool_result` pairs — precisely this loop — silently misses the cache
with no error. A test asserts `cache_read_input_tokens > 0` across repeated
runs, because every cache invalidator fails silently.

## 6. Isolation

Four mechanisms, none of them "the code is careful":

1. **Overlay keyed by task.** Every pending edit carries `task_id`. There is no
   query in the system that reads another task's overlay. Rows also carry
   `lease_epoch`, so a reclaimed run cannot interleave with its own zombie (§7).
2. **One active task per project**, by partial unique index (§3.1). Two agents
   cannot be mid-flight on the same project, so they cannot interleave edits.
3. **Per-task compile work directory.** `compile_work_dir` is per project today,
   deliberately, because a surviving `.aux` makes a rebuild ~7s instead of ~36s.
   Agent compiles get `work/agent-<task_id>/` instead, so a run warms its own
   directory and two runs never share `.aux`. Removed at terminal status.
   The TeX cache stays per project — it is already split that way, and a
   project's own compiles sharing a font cache is the same tenant.
4. **`FOR UPDATE SKIP LOCKED` on claim**, exactly as `claim_next_job` does, so
   running two agent workers is safe and neither double-claims.

## 7. Long-running tasks

A run may take many minutes. It has to survive a worker restart without
starting over, and a worker crash without wedging the project.

**Checkpointing.** LangGraph's `PostgresSaver`, pointed at the same database,
with `thread_id = str(task_id)`. A worker killed at iteration 14 restarts,
claims the same task, and resumes rather than re-running fourteen iterations of
model calls and compiles.

`durability` is set deliberately rather than left at the default `"async"`,
which persists in the background and can lose the newest checkpoint on a hard
crash.

**The checkpoint tables are created by our Alembic revision, and
`checkpointer.setup()` is never called.** `setup()` runs a second, independent
migration system inside our database — its own `MIGRATIONS` list tracked in a
`checkpoint_migrations` table, guarded only by an in-process lock, which two
replicas cold-starting will race. `CLAUDE.md` says never create tables
directly, and this is that rule, not an exception to it.

**Retention is ours too.** The open-source `PostgresSaver` has no TTL and no
sweeper; the `ttl` block in `langgraph.json` is LangGraph Platform only. Worse,
the `messages` channel is rewritten **whole** on every step that touches it, so
turn *n* stores a blob containing all *n* messages — quadratic, and this design
puts file contents in those messages. Mitigations, in order of effect: only the
top-level graph gets a checkpointer; `prune(thread_ids, strategy="keep_latest")`
and `delete_thread()` on our own schedule once a task is terminal; `DeltaChannel`
for message history. Do not build on `ShallowPostgresSaver` — deprecated and
removed in 3.0.0.

**Leases, with a fencing token.** Claiming sets `claimed_by`, increments
`lease_epoch`, and sets `lease_expires_at = now + lease_seconds`. The claim
query treats a task as claimable when `queued`, or `running` with an expired
lease.

The lease is a **liveness** signal, not an estimate of how long the work takes —
a run may take an hour on a two-minute lease because the heartbeat keeps
extending it. Four rules, because eliminating simultaneous attempts is
impossible and the goal is containment:

1. **Heartbeat from a separate thread or timer, never the thread doing the
   work.** The `compile` tool blocks for up to `compile_queue_timeout_seconds`
   (120s) plus `compile_timeout_seconds` (300s) inside one node. A heartbeat
   that only runs at node boundaries dies mid-compile, the task is reclaimed,
   and two workers run the same run.
2. **Heartbeat timeout at 2–3x the interval.**
3. **Abort the worker's run immediately when a heartbeat is rejected.** A
   rejected heartbeat — the row's `lease_epoch` has moved — is the signal that
   this worker has been fenced. It stops; it does not finish its tool.
4. **Re-claim delay longer than the heartbeat timeout**, so a replacement
   attempt does not start before the evicted one has noticed.

**`lease_epoch` is what makes the above safe rather than hopeful.** Every
overlay write carries the writing epoch, and both overlay writes and accept
reject a stale epoch. Without it a reaped-but-alive worker keeps writing rows
for a run a second worker is already redoing, and the `(task_id, path)` key
silently interleaves two agents' output into one reviewed diff.

**`compile_jobs` deliberately keeps wall-clock staleness** and gains no lease.
Two nested liveness leases would be two things to get right; one liveness lease
on the agent run plus one deadline on the compile is coherent, and
`reap_stale_jobs` already handles a dead compile worker.

**Wall-clock ceiling.** `deadline_at` is set at submit. `observe` checks it
every pass. Separate from the iteration ceiling because a run can be slow
without being long: twelve cold compiles is minutes at a low iteration count.

## 8. Loop prevention

Four independent brakes. Any one of them ends the run with a `halt_reason` the
user can read.

1. **A step budget in state, with `recursion_limit` as the fuse behind it.**
   `recursion_limit` is *not* the loop guard: on current Python LangGraph it
   defaults to 10,007 super-steps, it is an off-by-one that can fire *after* a
   graph has successfully finished, and `with_config()` silently ignores an
   attempt to lower it when the value equals the env default. It is set
   explicitly as a **top-level** config key — under `configurable` it does
   nothing at all — and sized for one `plan`, N `act`s and one `observe` per
   iteration.

   The graceful exit is `langgraph.managed.RemainingSteps`: route to `finalise`
   while steps remain rather than letting `GraphRecursionError` escape.
   `remaining_steps < 2` is the threshold `create_react_agent` uses internally.

2. **Hard ceilings**, checked in `observe` against the counters on the task row:
   max iterations, max compiles, max total tokens, wall-clock deadline. On the
   row and not in memory, so a resumed run cannot reset them.

3. **No-progress detection.** Two cheap signals:
   - Identical diagnostic signature across N consecutive compiles. The
     signature hashes the **full deduplicated** `(file, line, message)` set from
     `parse_log`, not the ranked top-N shown to the agent — otherwise genuine
     progress below the display cut reads as stagnation. Default N = 3.
   - The same replacement applied to the same path twice in a row, compared
     against the previous write step for that path in `agent_steps`. The step
     log rather than the overlay because it also records the attempts
     `edit_file` *refused* — an agent retrying a replacement that matches
     nothing is looping just as surely as one that keeps applying the same
     change, and only the step log sees that.

4. **Token ceiling with real accounting.** `max_tokens` is only a brake if the
   tokens are actually counted, which is why all four counters of §3.1 are
   recorded per step. This also satisfies roadmap item 2.6, which calls cost
   telemetry non-optional.

A brake is not a failure. A run that hits a ceiling with useful edits in the
overlay goes to `awaiting_review` with the `halt_reason` recorded, rather than
throwing the work away.

## 9. Conflicts, accept, and reversibility

Every agent action must be reversible without corrupting data. Four layers.

**Before accept: nothing to reverse.** The project is untouched. Cancel,
reject, crash, ceiling — in all cases the overlay rows are the only residue.
This is the main reason for the overlay design.

**At accept: re-apply, do not compare versions.**

The earlier draft of this spec compared `base_version` against the file's
current version and aborted the entire accept on any mismatch. That is wrong,
and the evidence is specific. The same design shipped in Claude Code's edit
tool as an mtime check: the issue stayed open for sixteen months, the dominant
trigger was **not** concurrent users but the product's own post-write hooks
bumping the file between read and write, failed files often became permanently
unwritable, and the shipped fix *loosened* the check. Lumen has the identical
self-trigger already in git history — `605fcc7` "Save unsaved edits before
compiling" and `b71e722` "Send the whole buffer when saving" — so the agent
calling `compile` would bump the version and abort its own accept.

Because `edit_file` stores **operations** rather than a result (§3.3), accept
re-applies them to the file's current content:

| At accept | Outcome |
|---|---|
| `base_content_sha256` matches current | Apply. Result equals the reviewed preview. |
| Content moved, every `old_string` still matches exactly once | **Apply.** A human editing elsewhere in the file is not a conflict. Flag that the result differs from the preview. |
| An `old_string` matches zero times | `conflicted`. A human changed that exact region. |
| An `old_string` matches more than once | `conflicted`. Ambiguous; refuse rather than guess. |

This needs no merge library and no three-way merge, which is the whole reason
`edit_file` and this policy were designed together. A string replacement that
still matches uniquely is unambiguous by construction.

**Per-file, not all-or-nothing.** Accept takes a set of paths; the default
button accepts all cleanly-appliable ones. One conflicted file no longer forces
discard-and-rerun of an entire reviewed run — which was the most expensive
recovery path in the previous design. Each accept is still one transaction over
its subset, so partial application within a call is unreachable.

Per-file also matters for review quality: Anthropic's own telemetry has users
approving ~93% of permission prompts, with attention falling as prompt count
rises, and oversized diffs are among the strongest predictors of shallow
review. One Accept button on a twelve-file diff gets clicked. This does not
solve review fatigue — nothing does — but it is why every tool a human sits in
front of offers per-file or per-hunk accept.

**Read-set drift warns; it does not block.** If the agent read `preamble.tex` at
version 3 and only edited `chapter2.tex`, a bump to `preamble.tex` does not
abort anything: aborting on read-set drift means long runs on an active project
never land. The review UI shows which files the run's reasoning depended on and
which have since moved, and mid-run the drift is fed back into the agent's
context rather than failing the run.

**Auto mode runs the identical accept path.** It is not a bypass. On a clean
re-apply it completes; on any conflict it falls back to `awaiting_review` with
the conflicts marked. Auto mode means "do not ask me when it works", not "write
over whatever is there" — skipping the guard would silently destroy a
concurrent human edit, which is the exact corruption this section exists to
prevent.

Accept also runs `ensure_project_fits`, so applying a run cannot push a project
past `project_max_bytes`.

**After accept: undo.** Each applied row knows its `applied_snapshot_id`, and
therefore the snapshot that preceded it. Undo writes *new* snapshots restoring
the previous content — it does not delete anything. The snapshot table stays
append-only, so the undo is itself undoable, and the history shows what actually
happened rather than pretending the run never did. A created file is reverted by
deleting the file entry instead, which is safe because the run created it and no
content preceded it.

Undo is available while the applied snapshots are still the latest for their
files, and that condition is re-checked **inside the undo transaction** — the
version it was offered under can move while the user is looking at the button.
Once a human has edited one, undo is refused with a 409 and the user is pointed
at version history, because restoring then would discard their work.

## 10. Observability and the injection channel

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

**Two untrusted channels feed the model, and there is no fix for that.** File
contents via `read_file`, and compiler output via `read_log`. A project imported
from the internet can carry instructions in a `.tex` comment, and `\typeout`
writes attacker-chosen text verbatim into the log. Combined with `edit_file`,
that is a path from "text in a zip" to "LaTeX of the attacker's choosing gets
compiled".

What is cheap and worth doing: deliver file content and diagnostics as a marked,
structurally isolated, non-instruction channel; feed parsed diagnostics rather
than raw log text (§4); truncate hard; strip control characters.

**None of it is a boundary**, and the spec should not pretend otherwise. Every
published prompt-injection defence falls to adaptive attack, and the only
structurally sound designs buy safety by removing the agent's ability to do
open-ended work. What actually bounds the damage here is the surrounding
architecture: `review` as the default mode, no credentials in the compile
container, no egress from it, the overlay keeping the project untouched until a
human says otherwise, and the key never sitting on the Docker host (§2).

**`auto` mode on a project with imported content is the combination with no
defence**, and the docs say so in those words.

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
| GET | `/agent/tasks/{task_id}/diff` | per-file preview, conflict state, read-set drift |
| POST | `/agent/tasks/{task_id}/accept` | apply; body takes `paths`, default all |
| POST | `/agent/tasks/{task_id}/reject` | discard overlay, or named paths |
| POST | `/agent/tasks/{task_id}/cancel` | stop a running task |
| POST | `/agent/tasks/{task_id}/undo` | revert an accepted run |

Cancel sets `status=cancelled`, and also cancels any in-flight compile job for
the task through the existing `cancel_job` — otherwise a user who cancels waits
out a 300-second build watching a spinner. `observe` sees the status on its next
pass and halts. Partial work survives in the overlay, which satisfies roadmap
item 2.4.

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
AGENT_CACHE_WRITE_MULTIPLIER   default 1.25
AGENT_CACHE_READ_MULTIPLIER    default 0.10
AGENT_MAX_ITERATIONS           default 25
AGENT_MAX_COMPILES             default 20
AGENT_MAX_TOKENS               default 2_000_000
AGENT_MAX_WALL_SECONDS         default 1800
AGENT_NO_PROGRESS_LIMIT        default 3
AGENT_LEASE_SECONDS            default 120
AGENT_HEARTBEAT_SECONDS        default 45
AGENT_POLL_SECONDS             default 2.0
AGENT_MAX_FILE_BYTES           default 1_048_576
AGENT_STEP_PAYLOAD_MAX_BYTES   default 8192
AGENT_DEFAULT_MODE             default review
```

No bare `os.getenv` outside the `__main__` entrypoint, per `CLAUDE.md`.
`AGENT_MAX_COMPILES` defaults to 20, which is the order of magnitude
`docs/product/ai-agent-vision.md` §8 has in mind when it says an agent session
gets a compile budget.

`AGENT_HEARTBEAT_SECONDS` is deliberately well under a third of
`AGENT_LEASE_SECONDS`, per §7.

The default mode is `review`. An agent that silently rewrites a thesis is not a
good first impression; auto-approval is a choice the user makes.

## 13. Frontend

The agent panel already exists as a shell in the editor workspace
(`ui-agent-panel.jpg` in the FYP figures). Wiring it up, per roadmap 2.7:

- A prompt box and a mode toggle.
- A live step list while the task runs: node, tool, one-line summary, duration.
- Running totals: iterations, compiles, cost.
- A cancel button.
- On `awaiting_review`, a per-file diff with accept and reject per file, an
  accept-all default, conflicted files called out, and read-set drift shown as a
  warning rather than a blocker.
- After accept, an undo affordance while it is still valid.

State in `app/<route>/use-<route>-hook.ts`, colours from the semantic tokens in
`globals.css`, calls through `lib/http/client.ts` on relative paths. No new
component conventions; the existing skills in `.claude/skills/` cover it.

## 14. Testing

Backend (`cd backend && pytest`):

- Tool unit tests: path traversal refused, toolchain-executed names refused,
  oversized content refused, `read_file` returns the overlay not the snapshot.
- `edit_file`: zero matches refused, two matches refused, `replace_all` honoured,
  operations compose across successive edits to one path.
- Materialisation: a compile inside a task sees overlay content, and a compile
  outside one does not.
- Ceiling tests: a stub model that never stops, asserted to halt on each brake
  with the right `halt_reason`; `RemainingSteps` exits before
  `GraphRecursionError` can.
- No-progress tests: identical diagnostics three times halts; identical write
  twice halts; progress below the display cut does **not** halt.
- Isolation: a second submit on an active project returns 409; two overlays on
  different tasks do not see each other; a stale `lease_epoch` write is refused.
- Resume: a node interrupted mid-tool re-runs at most one tool; a replayed
  compile step returns the recorded result instead of enqueuing a second job.
- Accept: clean re-apply; re-apply over an unrelated human edit succeeds and is
  flagged as differing from the preview; zero-match and multi-match conflict;
  per-file accept leaves the others pending; auto mode falls back to
  `awaiting_review` on conflict.
- Undo: content restored, snapshot table still append-only, undo refused inside
  the transaction when the file moved after the button was offered.
- Cost: all four token counters recorded; `cache_read_input_tokens > 0` across
  repeated runs with an identical prefix.

Frontend: `tests/unit/agent/` for the state reducer,
`tests/e2e/agent/` tagged `@backend` for the submit → review → accept flow with
`proof` screenshots, per `frontend/tests/README.md`.

The model is stubbed in every backend test. Nothing in CI calls the real API.

## 15. Build order

Each step ends with a working system and its own commit or small series of
commits, per the project's commit discipline.

1. **Overlay-aware materialisation.** `materialise_project` grows a
   `content_resolver`; default behaviour unchanged, existing tests still pass.
   First because §4.1 is load-bearing and everything after it is pointless if
   this does not work.
2. **Migration and models.** Three tables, the partial unique index, the
   checkpointer tables, and `compile_jobs.agent_task_id`.
3. **Tool registry and the file tools.** `list_files`, `read_file`, `edit_file`,
   `write_file`, with overlay read-through and the match rules. Unit tested
   without any model.
4. **Compile integration.** `compile` and `read_log`, per-task work directory,
   `agent_task_id` threading, task-scoped log reads. Still no model.
5. **Accept, reject, undo.** The re-apply policy, per-file accept, conflict
   marking, `ensure_project_fits`, undo with the in-transaction re-check. Fully
   testable with a hand-written overlay and no model at all.
6. **The graph.** `plan`/`act`/`observe`/`finalise`, one tool per `act`, step
   logging, four-counter cost accounting, refusal handling, against a stubbed
   model.
7. **The brakes.** Ceilings, `RemainingSteps` exit, no-progress detection.
   Tested with a stub model that refuses to stop.
8. **The worker.** Claim with skip-locked, fencing epoch, off-thread heartbeat,
   checkpointer, resume, retention job.
9. **The API.** Nine endpoints.
10. **The panel.** Frontend wiring and e2e.
11. **LangSmith.** Env-var only, off by default, documented with the privacy
    caveat.

Steps 1–5 need no API key and no model, and step 5 is where most of the
correctness risk lives. If anything in this spec is wrong, it is most likely in
6–8.

## 16. Open questions

None blocking. Three to revisit after the first real runs:

- Whether `AGENT_MAX_ITERATIONS` of 25 is generous or stingy in practice. It is
  a config value; measure before changing it.
- Whether agent compiles should have their own concurrency class. They share
  `compile_max_concurrent_per_user = 2` with the user's own Compile button
  today, so an agent run can starve it. Tracked as C8 in the review findings.
- Whether `review` stays the default once users trust it. It should, for
  imported projects, for the reason in §10.
