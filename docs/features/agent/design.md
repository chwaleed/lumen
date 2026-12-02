# Module 5 — Automated LaTeX Agent

Design spec. Status: all review findings applied
(`2026-11-29-automated-agent-review-findings.md`). Durability is DBOS, used for
queueing and recovery but not for step replay — see §7 and
[ADR 0012](../../decisions/0012-dbos-for-durability-not-for-replay.md). Not yet
implemented; nothing blocking.

The agent reads a project, edits its files, compiles, reads the log, and
iterates until the document builds clean or a ceiling stops it. Every run is
isolated, fully logged, bounded, and reversible.

## 1. Scope

In scope for v1:

- A new `src/agent/` package in the backend and a second worker process.
- Nine tools: `list_files`, `outline`, `locate`, `search`, `read_file`,
  `edit_file`, `write_file`, `compile`, `read_log`.
- Two modes: auto-approval (apply at the end without asking) and manual
  review (hold the edits, user accepts or rejects).
- Accept per file or all at once.
- Append-only per-node transcript, which is the system of record.
- Undo for an accepted run.
- Cost and token telemetry per step, and a per-user spend ceiling on top of the
  per-run ones.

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

### 1.1 How we decide what to add

Nothing here will be right every time. Retrieval will sometimes fail to find
the section a user meant; the no-progress detector will sometimes stop a run
that was about to succeed. The useful question is never "is it accurate?" but
**"what does this cost, and what does it buy?"** — and a feature whose benefit
is small relative to its cost gets skipped, not perfected.

That is a standing rule for this module, not a one-off judgement, and it is why
the cheap-and-exact options in §4.2 are preferred over a semantic index even
though a semantic index would catch more cases.

A rule like that is worthless without an instrument, so it has one. The
telemetry of §3.1 already records tokens and cost per step and per run. Two
counters are added to make retrieval judgeable on the same terms:

- **retrieval misses** — a run where the agent searched, found nothing, and the
  user's subsequent message indicated it had looked in the wrong place.
- **tokens spent on retrieval** — the share of input tokens attributable to
  `outline`, `locate`, `search` and `read_file` results.

A proposal to add anything heavier — a semantic index being the obvious
candidate — is argued against those two numbers. If misses are rare, the
cheaper design was right and the index is not worth its upkeep. If misses are
common *and* retrieval is already a large share of spend, the index pays for
itself. Either way the decision is measured rather than assumed, which is the
whole point of the rule.

## 2. Why a worker, not a request handler

This mirrors a decision the project already made for compilation
(`docs/decisions/0011-postgres-as-the-compile-queue.md`). An agent run is minutes of
wall-clock with dozens of model calls; it cannot live inside an HTTP request.

```
POST /projects/{id}/agent/tasks   ->  agent_tasks row + DBOS enqueue
                                        |
       agent worker dequeues it <--------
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

**The agent worker runs as a compose service**, `python -m src.agent.worker`,
not as a host process. The compile worker stays on the host because it drives
the Docker daemon directly; the agent worker is the opposite shape and the two
should not be confused.

This is a security decision first. The agent enqueues a `compile_jobs` row
rather than shelling out to `compile.sh`, so the process holding
`ANTHROPIC_API_KEY` **never needs the Docker socket** — and it must never have
it. `compile/compile.sh` already carries the matching warning: anything in the
compile container's environment can be read back out with
`\input{/proc/self/environ}` and lands in the log that is returned to the user.
Keeping the key in a container that has no socket keeps it out of that blast
radius entirely.

It is also simpler than what the compile worker has to live with. `CLAUDE.md`
documents the cost of running a host process against a composed database:
Postgres is not published, so `POSTGRES_CONNECTION_STRING` has to be pointed at
the container's IP by hand. As a compose service the agent worker reaches
Postgres by service name and that problem does not exist.

Deployment is a single server, so there is exactly one agent worker process.
That is also the configuration DBOS recovers automatically: on a single node it
scans for incomplete workflows at startup, where a distributed deployment would
need coordination to decide who recovers what (§7).

## 3. Data model

Three tables, one Alembic revision. DBOS keeps its own state in a separate
`dbos` schema, brought up to date from the same migration run — see §7.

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
| `workflow_id` | varchar(128) null | the DBOS workflow handle, for cancel and for tracing |
| `workflow_version` | varchar(64) null | the `application_version` it started under; see §7.0 |
| `max_iterations` | int | snapshotted at submit |
| `max_compiles` | int | snapshotted at submit |
| `max_tokens` | int | snapshotted at submit |
| `deadline_at` | timestamptz | submit time + wall-clock ceiling |
| `review_expires_at` | timestamptz null | set when entering `awaiting_review`; see §7.1 |
| `iterations_used` | int default 0 | |
| `compiles_used` | int default 0 | |
| `input_tokens` | int default 0 | uncached input only |
| `cache_creation_tokens` | int default 0 | bills at 1.25x |
| `cache_read_tokens` | int default 0 | bills at 0.1x |
| `output_tokens` | int default 0 | |
| `cost_microdollars` | int default 0 | integer; floats do not belong in money |
| `retrieval_tokens` | int default 0 | input tokens from outline/locate/search/read_file results; see §1.1 |
| `retrieval_missed` | bool default false | set when the agent searched and looked in the wrong place; see §1.1 |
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
| `result_sha256` | char(64) null | so no-progress detection can compare results, not just arguments (§8) |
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

`ctx` carries `task_id`, `project_id`, `user_id`, and a session factory. A tool never receives a long-lived session; it opens and closes its
own, because the compile tool blocks for minutes and must not hold a pooled
connection while it does.

The nine v1 tools:

- **`list_files`** — the project's file tree. Reads `list_project_files`. Paths
  and sizes only, no content.
- **`outline()`** — the document's sectioning skeleton: every `\part`,
  `\chapter`, `\section`, `\subsection` and `\subsubsection`, with its `\label`
  if it has one, as `(path, line, level, title, label)`.

  This is the tool that makes a 300-page thesis tractable without a semantic
  index, and the reason is arithmetic. A thesis that size has perhaps 200
  headings; at roughly ten tokens each that is **~2,000 tokens** — so the entire
  navigable structure of the document fits in context, and the agent can reason
  about where a topic lives the way a person glances at a table of contents.
  Semantic search exists because a corpus will not fit in context. An outline
  will.

- **`locate(page)`** — a PDF page number to source positions, as
  `(path, line_range)`, read from the `.synctex.gz` of this task's last compile.

  Page numbers do not exist in the source: `ch3.tex` line 400 might be page 42
  or page 58 depending on figures, fonts and margins, because TeX decides at
  typeset time. So no amount of searching finds "page 42". SyncTeX is exactly
  the PDF-to-source index, and Lumen already produces it — `compile.sh` passes
  `-synctex=1`, the worker stores `synctex_path`, and nothing has consumed it
  until now.

  This is **exact, not approximate**, which is the whole appeal: no similarity
  threshold and no false positives. Two constraints. It reflects the *last*
  compile, so it is stale until the task has compiled once — the tool says so
  rather than guessing. And synctex records work-directory paths, which are
  mapped back to project paths through the list `materialise_project` already
  returns.

- **`search(pattern, scope=None, path_glob=None, max_results=50)`** — regex
  across the project, reading through the overlay the same way `read_file` does.
  Returns `(path, line_number, line, where)` with each line truncated.

  `scope` is a section identifier from `outline()` or a `(path, line_range)` from
  `locate()`. Scoped search is the second half of §4.2 and the reason this tool
  is cheap on a large document: a flat search for "compile" across 300 pages can
  return hundreds of hits, and scoped to one section it returns five. Result
  size matters more than search speed here, because context is resent every
  iteration — hundreds of hits entering context on iteration 3 are still being
  paid for on iteration 25.

  Results are **ranked by where they matched**, not just by position: a hit in a
  heading or a `\label` outranks one in the first paragraph, which outranks one
  in body text. A `\label` is often the better signal of the two, because it is
  a name the author chose for the idea rather than prose about it — closer to
  how someone describes their own work out loud. Any `\index{}` entries are
  searched on the same footing, since an index is an author-curated topic map
  already sitting in the source.

  Without any of this, "where is this macro defined" costs twenty `read_file`
  calls and the whole preamble in context. Anthropic's own harness ships `glob`
  and `grep` as separate unprivileged tools for the same reason.
- **`read_file(path, offset=None, limit=None)`** — the content the agent should
  see, which is the overlay's `preview_content` if a row exists for this task,
  otherwise the latest snapshot. Without the overlay read-through, the agent
  would edit a file, read it back, and see its own change missing.

  Paged, with a byte ceiling per call. A whole-file read over the ceiling is
  **refused** with a message naming the ceiling and the file's length, rather
  than truncated silently — a silent truncation makes the agent reason about a
  document it cannot see the end of. A thesis chapter is precisely the file
  where this matters.

  Records `(path, version, content_sha256)` in the step's `tool_output` — that
  is the read set of §3.2. The hash is of the **whole file at that version**
  even when the read was partial, so drift detection in §9 does not care how
  the agent chose to page.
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
  rewrites only.

Both write tools refuse, and these are enforced in the tool rather than left to
the scope section:

| Refused | Because |
|---|---|
| A path outside the project, or one that normalises outside its root | Trust boundary; the same rule `safe_component` applies at materialise time |
| A name `is_executed_by_toolchain` returns true for | `latexmkrc`, `.latexmkrc`, `texmf.cnf` are run by the toolchain, not typeset. Added to `shared/project_files.py` for the compile path; the agent inherits it |
| A file entry with `file_url` set | S3-backed asset. It has no snapshot, so no base to record and nothing for the resolver to override (§4.1). The agent edits text, not binaries |
| Content over `AGENT_MAX_FILE_BYTES` | |
| `write_file` to a path that already exists | That is an `edit_file`. Refusing it stops a whole-document overwrite masquerading as a create, which is the one shape that loses a human's work without appearing in a diff |
| Any delete, move, or rename | No such tool exists. The exclusion is enforced by absence, not by a check |
- **`compile()`** — inserts a `compile_jobs` row carrying `agent_task_id`, waits
  for it to settle, returns status, error count, and duration. Counts against
  `compiles`, not `iterations`. Passes `--halt-on-error`, which `compile.sh` already supports for exactly this
  caller.

  **Agent compiles get their own concurrency slot.** `claim_next_job` applies
  `compile_max_concurrent_per_user = 2` today; if agent compiles shared that
  pool, a running agent would starve the user's own Compile button — the one
  thing they are most likely to press while watching the agent work. So the
  claim query partitions on whether `agent_task_id` is set: 2 interactive plus
  `AGENT_MAX_CONCURRENT_COMPILES_PER_USER` (default 1) agent compiles per user.
  That is a deliberate capacity increase from 2 to 3, and the alternative is a
  feature that makes the editor feel broken while it runs.

  **A queue timeout is a tool error, not a run failure.** With its own slot an
  agent compile should rarely wait, but `compile_queue_timeout_seconds` is 120s
  and a stopped compile worker would otherwise kill the whole run. The tool
  returns the timeout as a retryable error the model can see and react to; only
  the ceilings end a run.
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

### 4.2 Finding the right part of a long document

Two kinds of request, with different answers, and neither needs an embedding
store.

**"Fix this on page 42."** `locate(42)` → file and line range → read it. Exact.

**"Fix the part where I discussed X."** Two stages, coarse then fine:

```
outline()                      ~2,000 tokens for a 300-page thesis
  -> pick the plausible section(s)
search(pattern, scope=that)    five hits, not five hundred
  -> read_file(path, offset, limit)
```

**Scope by section, not by page.** Pages are a typeset artifact — they move when
a figure resizes or a margin changes — so retrieval scoped by page is coupled to
the last build. Sections are stable in the source. A page number is therefore a
**translation at the boundary**, used because it is the frame of reference the
*user* speaks in, converted to a section or line range immediately, and never the
unit the agent works in. `locate` and `outline` then feed the same downstream
path, which keeps the tool surface small.

**On ambiguity, read the candidates — do not guess.** When `outline()` returns
three plausible sections, headings and their opening lines are cheap, so the
agent reads them and decides, or asks. Editing the wrong chapter of a 300-page
thesis is exactly what review mode exists to catch, and it is much better not to
need catching.

#### Where this degrades, and what it does then

This strategy trades on the document having a hierarchy. Stated plainly so the
failure is designed rather than discovered:

| Document | Behaviour |
|---|---|
| Well sectioned with labels | Two-stage as above. The intended path. |
| Sectioned, no labels | Same, minus the `\label` ranking signal. Slightly worse ordering, no functional loss. |
| **One long file, no sectioning** | `outline()` returns empty. The agent **falls back to flat `search` scoped by file**, with ranked results and paged reads. Degraded, not broken. |
| Paraphrase with no shared vocabulary | The genuine miss. See below. |

The empty-outline case needs saying out loud, because the failure is otherwise
silent: an agent that searches an empty outline will conclude the topic is not
in the document. `outline()` returning nothing is reported as *"this document
has no sectioning"*, not as *"no match"*, so the agent falls back instead of
giving up.

**The residual gap is vocabulary mismatch** — the user says "the bit about making
builds faster" and the document says "compile latency". Two things soften it.
The agent is a language model, so it can expand the query itself and try
several terms rather than one. And headings in academic writing tend to use the
document's own terminology, which is also the terminology an author reaches for
when describing their own thesis.

What is left after that is the case a semantic index would catch, and per §1.1
it is not worth its upkeep until the retrieval-miss counter says otherwise.
Adding one later is a module and one `register()` call, the same shape as the
Google Scholar tool §4 already anticipates — so this is a deferral, not a
foreclosure.

A side benefit worth noting: a `locate`-derived line range gives the overlay a
tighter base for the conflict check in §9, because the agent is editing a known
region rather than a whole file it happened to read.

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
   query in the system that reads another task's overlay.
2. **One active task per project**, by partial unique index (§3.1). Two agents
   cannot be mid-flight on the same project, so they cannot interleave edits.
3. **Per-task compile work directory.** `compile_work_dir` is per project today,
   deliberately, because a surviving `.aux` makes a rebuild ~7s instead of ~36s.
   Agent compiles get `work/agent-<task_id>/` instead, so a run warms its own
   directory and two runs never share `.aux`. Removed at terminal status.
   The TeX cache stays per project — it is already split that way, and a
   project's own compiles sharing a font cache is the same tenant.
4. **A DBOS queue, not a claim loop.** Work handoff is `queue.enqueue()`, which
   is durable by construction, so there is no claim query to get wrong and no
   window in which two workers hold one task (§7).

### 6.1 Fair use, and the ceiling that actually bounds spend

Every ceiling in §3.1 is **per run**, and the lock in §6 is **per project**. A
user with ten projects therefore has ten concurrent runs and ten times the
budget, which means the per-run ceilings bound nothing in aggregate. At the
default of 2M tokens one run is roughly $18 on `claude-opus-5`.

This is the cheapest attack on the system and it needs no authentication
bypass: upload a project that always fails to compile with a large log, point
the agent at it, and walk away. Cost grows roughly **quadratically in step
count**, because every pass resends the accumulated context. Two ceilings, at
different places, for different reasons:

**Concurrency, enforced at claim.** `AGENT_MAX_CONCURRENT_PER_USER` (default 1),
applied in the claim query the way `claim_next_job` already applies its
per-user limit: candidates read, filtered in Python, then the chosen row locked.
Tasks over the limit stay `queued` rather than being rejected, which is both
better UX and the existing pattern.

**Spend, enforced at submit.** `AGENT_USER_COST_CAP_MICRODOLLARS` over a rolling
24 hours, summed from `agent_tasks.cost_microdollars` for that user. Checked in
the request path before the task row is created, and returning 429 — a quota, not
a validation error. At submit rather than at claim because a task rejected by
budget should say so immediately; one left queued until a budget frees up is a
task that looks broken.

**The run's own ceiling is clamped to what is left of the budget**, and that is
what makes the cap real rather than advisory. Admitting a run whose per-run
ceiling exceeds the remaining budget would let a single run overshoot a $5 cap
to $18, which is not a cap. §3.1 already snapshots ceilings onto the task row
at submit, so this costs nothing extra:

At $25 per million output tokens, one output token costs 25 microdollars, so:

```python
spent      = sum of cost_microdollars for this user over the window
remaining  = max(0, AGENT_USER_COST_CAP_MICRODOLLARS - spent)
affordable = remaining // round(AGENT_OUTPUT_COST_PER_MTOK)   # µ$ per token
max_tokens = min(AGENT_MAX_TOKENS, affordable)
```

Priced at the **output** rate throughout, which is the conservative direction:
output is the dearer of the two, so a run billed partly at input and cache-read
rates can only under-spend the budget, never over-. A user with 20¢ left gets a
short run that stops with a `halt_reason` naming the budget — not a refusal, and
not a surprise invoice.

Submit returns 429 only when `affordable` is below a floor worth starting
(`AGENT_MIN_TOKENS`), because admitting a run that can afford four tokens is
just a confusing way to fail.

Both limits are per user, not per project, because per-project is the boundary
the attack walks around.

## 7. Long-running tasks

A run may take many minutes. It has to survive a worker restart without
starting over, and a worker crash without wedging the project.

**Durability comes from DBOS, not from a LangGraph checkpointer.** LangGraph
supplies the graph shape; DBOS Transact supplies durable execution. There is no
`PostgresSaver` anywhere in this design, and that is deliberate — two state
stores could only disagree, which is the argument ADR 0011 already made about
the compile queue.

DBOS is a **library, not a server**: it runs in the agent worker's own process
and writes its state to Lumen's existing Postgres, in its own `dbos` schema.

**It is used for durable queueing, per-user concurrency and recovery
triggering — not for step-level replay.** That is ADR 0012, and it is what makes
DBOS's two costs stop applying to us rather than merely be managed. Resume
rebuilds from `agent_tasks` and `agent_steps`, which are already the system of
record because the transcript and reversibility requirements demanded it.
Replay granularity is therefore **one iteration, not one step**.

What that removes from this spec outright:

- No second migration system in `public`. DBOS's tables live in schema `dbos`.
- No quadratic checkpoint growth. `PostgresSaver` rewrites the whole `messages`
  channel on every step that touches it, and this design puts file contents in
  those messages.
- No hand-rolled claim, lease, heartbeat or fencing epoch. See below.
- No checkpoint pruning in §7.1.

**Migrations go through Alembic, and this needs care.** `DBOS.launch()` migrates
its own system schema, which races `migrations/env.py` — the same class of
problem `checkpointer.setup()` had, and `CLAUDE.md` forbids creating tables
outside Alembic either way. The fix is documented and upstream has an open issue
asking for it to be cleaner: call

```python
DBOS.migrate(system_database_url=..., schema="dbos")
```

from `migrations/env.py` **before** Alembic's own revisions run, serialised with
a Postgres session advisory lock so two concurrent `alembic upgrade head` runs
cannot race. Then `DBOS.launch()` finds the schema already current.

**Queues replace the claim-and-lease machinery.** `DBOS.register_queue()` takes
the limits this design was going to hand-roll:

| Need | Previously | Now |
|---|---|---|
| Durable work handoff | `FOR UPDATE SKIP LOCKED` claim loop | `queue.enqueue()` — "guaranteed to eventually execute even if your app is interrupted" |
| Per-user concurrency (§6.1) | per-user filter in the claim query | `partition_concurrency`, partitioned on `user_id` |
| One active run per project | partial unique index | index **stays** — it also guards `awaiting_review`, which is not a queue state |
| Worker death mid-run | `lease_epoch` + off-thread heartbeat + 4 rules | automatic: on a single node, DBOS scans for incomplete (`PENDING`) workflows at startup and recovers them |

`lease_epoch`, `claimed_by`, `lease_expires_at`, the heartbeat setting and all
four heartbeat rules are **deleted**. The hardest part of the previous
design — a heartbeat that had to run off the thread blocked by a 420-second
compile — simply stops existing, because DBOS does not need liveness pings to
know a process died; it looks for unfinished workflows when the process comes
back.

### 7.0 Why a deploy cannot orphan a run

**DBOS only recovers workflows whose `application_version` matches the running
process.** That protects step replay: it stops a new build resuming a workflow
whose recorded step sequence it no longer matches. On DBOS Cloud, old instances
are kept alive to drain. On one self-hosted server there is nothing to drain to,
so left alone a deploy mid-run would leave the workflow `PENDING` with nobody
coming for it — worse than a failure, because it looks healthy.

Per ADR 0012, that guarantee is not one this design relies on, so the trap is
disarmed in three moves rather than avoided by discipline:

1. **`application_version` is pinned to a constant workflow-contract string**,
   never a build identifier. A deploy does not change it, so the common case
   never arises.
2. **Resume reads our tables, not DBOS step results.** A task's position is
   `agent_steps` plus the counters on `agent_tasks`. Nothing about continuing a
   run depends on matching a recorded step sequence.
3. **The sweeper re-enqueues any non-terminal task regardless of the version it
   started under.** This is the move that actually disarms it: version matching
   exists to protect a replay contract we are not honouring, so a mismatch is
   harmless. Even a deliberate version bump leaves in-flight runs continuing.

`agent_tasks.workflow_version` is still recorded — not to gate recovery, but so
that a run which behaved oddly can be traced to the code that ran it.

### 7.1 The sweeper

The agent worker runs one periodic sweep. Three unrelated-looking jobs that are
all the same job: nothing here cleans up after itself, and two of the three are
states that look healthy while being stuck.

**Expire abandoned reviews.** The partial unique index of §3.1 includes
`awaiting_review`, so a user who starts a run, looks at the diff, and closes
the tab leaves that project unable to run another agent task — forever.
`review_expires_at` is set on entering `awaiting_review`
(`AGENT_REVIEW_TTL_HOURS`, default 72), and the sweep auto-rejects past it with
a `halt_reason` saying so.

Auto-reject rather than auto-accept, and that asymmetry is the point: rejecting
discards an overlay and changes nothing, while accepting unreviewed edits after
a timeout is the behaviour nobody asked for. The expiry is shown in the panel so
it is not a surprise.

Keeping the lock and adding a TTL, rather than dropping `awaiting_review` from
the index: without the lock a project could accumulate several pending overlays
and the user would be choosing between competing diffs for the same files.

**Prune step payloads.** `agent_steps` is append-only and holds truncated file
bodies, so it grows without bound. After `AGENT_STEP_PAYLOAD_RETENTION_DAYS`
(default 30) on a terminal task, the sweep nulls `tool_input`, `tool_output` and
`message` while **keeping the row** — node, tool name, tokens, cost, duration
and timestamps all stay. The audit trail and the cost history survive; the bulk
does not. This is a redaction, not a delete, so the transcript still shows what
a run did and what it cost.

**Re-enqueue stranded runs.** A non-terminal task with no live DBOS workflow —
because the process died between the row being written and the enqueue landing,
or because its `application_version` no longer matches — is re-enqueued, not
failed (§7.0). Position comes from `agent_steps`, so continuing is safe
regardless of what version started it.

This is the one sweep job that exists because of DBOS rather than in spite of
it, and it is why the version trap is a non-event here.

One sweep, one schedule, idempotent, and safe to run on several workers at once
— each statement is a bounded `UPDATE ... WHERE` or a `DELETE`, not a
read-modify-write.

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

3. **No-progress detection**, ported from the shape OpenHands' `StuckDetector`
   arrived at rather than invented here. A sliding window over `agent_steps`,
   with three signals and one exemption.

   **Compare results, not just arguments.** Each signal keys on
   `(tool_name, tool_args_sha256, result_sha256)`. Identical arguments with
   differing output is legitimate work — an agent reading a file that keeps
   changing, or compiling after a real edit — and keying on arguments alone
   flags it as a loop. That specific false positive is a bug that had to be
   fixed in a shipped detector; no reason to reintroduce it.

   | Signal | Threshold |
   |---|---|
   | Same tool, same args, same result, consecutively | 4 |
   | Same tool, same args, same **error**, consecutively | 4 |
   | A/B alternation — `[A,B,A,B,A,B]` by even/odd index | 6 |

   Plus the diagnostic signature: identical across N consecutive compiles,
   hashing the **full deduplicated** `(file, line, message)` set from
   `parse_log` rather than the ranked top-N shown to the agent, or genuine
   progress below the display cut reads as stagnation. Default N = 3.

   **The exemption.** None of the above fires while the **error count is
   strictly decreasing** across compiles. An agent clearing fifty errors one at
   a time will repeat a near-identical diagnostic signature for many passes and
   is making exactly the progress we asked for. A measurable exemption beats
   the hand-maintained "exempt batch operations, incremental edits, retries
   with variation" lists other harnesses carry, because it is the definition of
   progress for this task rather than a guess at its shape.

   **Stall, then re-plan — halt only on the second stall.** The first trip does
   not end the run. It injects what the agent has already tried and an
   instruction to change approach, and lets it continue; the counter resets on
   progress and the run halts on the second trip. This is Magentic-One's
   pattern, whose threshold is also 2, and it is strictly better than halting:
   a stuck agent with budget left is usually one nudge away, and halting throws
   that away along with the overlay it had built.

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
DBOS_SYSTEM_DATABASE_URL       same Postgres as the app; schema `dbos`
DBOS_APP_NAME                  default lumen-agent
DBOS_APPLICATION_VERSION       PINNED to a workflow-contract version (§7.0),
                               never a per-build value
AGENT_MODEL                    default claude-opus-5
AGENT_EFFORT                   default high        (output_config.effort; Opus 5
                               removed budget_tokens, so depth is set here)
AGENT_MAX_TOKENS_PER_CALL      default 16_000      (caps thinking AND response
                               text together, so it needs headroom)
AGENT_INPUT_COST_PER_MTOK      default 5.00
AGENT_OUTPUT_COST_PER_MTOK     default 25.00
AGENT_CACHE_WRITE_MULTIPLIER   default 1.25
AGENT_CACHE_READ_MULTIPLIER    default 0.10
AGENT_MAX_ITERATIONS           default 25
AGENT_MAX_COMPILES             default 20
AGENT_MAX_TOKENS               default 2_000_000
AGENT_MAX_WALL_SECONDS         default 1800
AGENT_POLL_SECONDS             default 2.0
AGENT_MAX_FILE_BYTES           default 1_048_576
AGENT_MAX_READ_BYTES           default 262_144     (per read_file call)
AGENT_SEARCH_MAX_RESULTS       default 50
AGENT_OUTLINE_MAX_HEADINGS     default 2000     (a 300-page thesis has ~200)
AGENT_LOCATE_CONTEXT_LINES     default 40       (lines returned around a page hit)
AGENT_STEP_PAYLOAD_MAX_BYTES   default 8192
AGENT_DEFAULT_MODE             default review

# fair use, per USER -- the per-run ceilings above bound nothing in aggregate
AGENT_MAX_CONCURRENT_PER_USER            default 1
AGENT_MAX_CONCURRENT_COMPILES_PER_USER   default 1
AGENT_USER_COST_CAP_MICRODOLLARS         default 5_000_000   ($5 / 24h)
AGENT_MIN_TOKENS                         default 20_000      (below this, 429)

# no-progress detection (§8)
AGENT_REPEAT_LIMIT             default 4     same tool, args and result
AGENT_REPEAT_ERROR_LIMIT       default 4     same tool, args and error
AGENT_ALTERNATION_LIMIT        default 6     A/B/A/B/A/B
AGENT_NO_PROGRESS_LIMIT        default 3     identical diagnostic signature
AGENT_STALL_LIMIT              default 2     re-plan on the first, halt on this

# the sweeper (§7.1)
AGENT_REVIEW_TTL_HOURS                default 72
AGENT_STEP_PAYLOAD_RETENTION_DAYS     default 30
AGENT_SWEEP_INTERVAL_SECONDS          default 300
```

**The read ceiling: the spec moved, not the code.** This section said
`AGENT_READ_MAX_BYTES`, default 65,536; Phase 2 shipped `AGENT_MAX_READ_BYTES`
at 262,144, and both the name and the value differed. The shipped pair wins.
The name, because it matches `AGENT_MAX_FILE_BYTES` beside it and is already in
`config.py` and in the tests. The value, because `read_file` **refuses** rather
than truncating: the failure mode of too low a ceiling is a legitimate thesis
chapter the agent cannot read at all, not a degraded read, and 64 KB is inside
the range a real chapter reaches. A ceiling here exists to stop a runaway, not
to ration normal work.

`AGENT_USER_COST_CAP_MICRODOLLARS` defaults to $5 per day, below one run's
`AGENT_MAX_TOKENS` ceiling of roughly $18. That is intentional and not a
conflict: §6.1 clamps each run's snapshotted ceiling to the remaining budget,
so the daily cap binds and `AGENT_MAX_TOKENS` is only the upper bound on a
single run. The two defaults mean a fresh user gets one ~$5 run per day rather
than one $18 one. Raise it per deployment, with evidence.

No bare `os.getenv` outside the `__main__` entrypoint, per `CLAUDE.md`.
`AGENT_MAX_COMPILES` defaults to 20, which is the order of magnitude
`docs/features/agent/vision.md` §8 has in mind when it says an agent session
gets a compile budget.

The default mode is `review`. An agent that silently rewrites a thesis is not a
good first impression; auto-approval is a choice the user makes.

## 13. Frontend

The agent panel already exists as a shell in the editor workspace
(`ui-agent-panel.jpg` in the FYP figures). **It is the `ai` tab in the LEFT
sidebar** — the Sparkles button in `activity-bar.tsx`, which rendered
`components/editor-sidebar/sidebar-ai-tab.tsx`, 95 lines of hardcoded fake
conversation with no API calls. Named explicitly because "a shell in the editor
workspace" was read during Phase 5 as "no shell exists": a search for
agent-named files finds nothing, since the shell is called an AI tab. A second
panel was built and docked on the right before the mistake was caught, and the
editor briefly had two agent affordances with only the new one working.

Wiring it up, per roadmap 2.7:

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
  an `file_url` entry refused, `write_file` over an existing path refused,
  oversized content refused, `read_file` returns the overlay not the snapshot.
- `read_file` paging: a file over the per-call ceiling is **refused, not
  truncated**; `offset`/`limit` return the right lines; the recorded hash is of
  the whole file even for a partial read.
- `search`: reads through the overlay, respects `max_results`, truncates long
  lines; a heading or `\label` hit ranks above a body hit; `scope` confines
  results to the named section.
- `outline`: finds every sectioning level with its label; returns **empty with
  a "no sectioning" signal** -- not "no match" -- for a single unsectioned file,
  and the agent falls back to flat scoped search rather than concluding the
  topic is absent.
- `locate`: a page number maps to the right file and line range; reports
  staleness rather than guessing when the task has not compiled yet; work-dir
  paths are mapped back to project paths.
- Two-stage retrieval end to end: outline, then scoped search, then a ranged
  read -- asserted to cost fewer tokens than a flat search over the same
  fixture, because that is the claim §4.2 rests on.
- `edit_file`: zero matches refused, two matches refused, `replace_all` honoured,
  operations compose across successive edits to one path.
- Materialisation: a compile inside a task sees overlay content, and a compile
  outside one does not.
- Ceiling tests: a stub model that never stops, asserted to halt on each brake
  with the right `halt_reason`; `RemainingSteps` exits before
  `GraphRecursionError` can.
- No-progress tests, one per signal: repeat, repeat-with-error, A/B
  alternation, identical diagnostic signature. Plus the three that matter more
  than the four that fire:
  - identical arguments with **differing results** does **not** trip;
  - a strictly decreasing error count does **not** trip, even with an
    identical diagnostic signature;
  - the first stall **re-plans and continues**; only the second halts.
- Fair use: a second concurrent run for one user stays `queued` rather than
  being rejected; submitting over the daily cap returns 429; a user with a
  little budget left gets a run whose snapshotted `max_tokens` is clamped
  below the configured ceiling.
- Sweeper: an `awaiting_review` task past `review_expires_at` is auto-rejected
  and the project becomes submittable again; payload pruning nulls the bodies
  and **keeps** the row with its tokens and cost intact; running the sweep
  twice changes nothing the second time.
- Isolation: a second submit on an active project returns 409; two overlays on
  different tasks do not see each other.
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
2. **Migration and models.** Three tables, the partial unique index,
   `compile_jobs.agent_task_id`, and `DBOS.migrate()` wired into
   `migrations/env.py` behind an advisory lock (§7).
3. **Tool registry and the file tools.** `list_files`, `outline`, `search`,
   `read_file`, `edit_file`, `write_file`, with overlay read-through, paging,
   heading-weighted ranking, the match rules and the refusal table. Unit tested
   without any model. `locate` lands in step 4, since it needs a compile to have
   produced a `.synctex.gz`.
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
8. **The worker.** DBOS wiring: `DBOS.migrate()` from Alembic's `env.py`, a
   partitioned queue for the per-user limit, a pinned `application_version`,
   recovery-on-start, and the §7.1 sweep.
9. **The API.** Nine endpoints.
10. **The panel.** Frontend wiring and e2e.
11. **LangSmith.** Env-var only, off by default, documented with the privacy
    caveat.

Steps 1–5 need no API key and no model, and step 5 is where most of the
correctness risk lives. If anything in this spec is wrong, it is most likely in
6–8.

## 16. Open questions

Nothing blocking. The LangGraph-under-DBOS-replay spike that stood here is
**gone, not answered**: ADR 0012 does not use step replay, so there is no
determinism contract for LangGraph's executor to satisfy. LangGraph runs the
cycle in process; DBOS guarantees the cycle gets run and re-run if the process
dies. The two no longer have to agree about anything.

Three more to revisit after the first real runs, all of them numbers rather than
designs:

- Whether `AGENT_MAX_ITERATIONS` of 25 is generous or stingy in practice.
- Whether `AGENT_USER_COST_CAP_MICRODOLLARS` of $5/day is the right starting
  point. It is low on purpose; the clamp in §6.1 means raising it is safe.
- Whether the no-progress thresholds of §8 fire too eagerly. They are borrowed
  from a harness solving a different problem, and the error-count exemption is
  the part most likely to need tuning.

Deliberately not in v1, with the reason rather than a shrug:

- **Per-hunk accept.** Per-file is the granularity the overlay has. Finer is a
  UI change on the same table.
- **Streaming the transcript.** Polling already works for compiles; streaming
  is one call site later and buys nothing now.
- **A lease on `compile_jobs`.** DBOS owns liveness for the agent run and
  `reap_stale_jobs` already covers a dead compile worker — one mechanism per
  concern, neither nested in the other (§7).
- **Per-job rather than per-project TeX cache.** Measured: the cache must be
  writable, and a project's own compiles sharing one is the same tenant.
