# Agent Phase 4 — Durability and the Sweeper: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development.

**Goal:** A run survives a worker restart without starting over and a crash without
wedging the project, and nothing that looks healthy is quietly stuck.

**Architecture:** DBOS Transact as a library in the worker's own process — durable
queueing, per-user concurrency, recovery triggering. **Not** step-level replay: resume
rebuilds from `agent_tasks` and `agent_steps`, which are already the system of record.
Phase 3's `run_task` is the function DBOS wraps; it does not change.

**Tech Stack:** `dbos` (verified installed; `DBOS.migrate(system_database_url, *, schema=…)`
and `Queue(partition_concurrency=…)` both exist as §7 describes), Alembic, Postgres 16.

## Global Constraints

- **`run_task` does not change.** Phase 3 made it a plain function precisely so this
  phase could wrap it. If a task needs to edit `src/agent/graph/`, stop and report.
- **The default test run must not need Postgres or a model.** DBOS needs Postgres, so
  DBOS-touching tests are marked `postgres` and deselected by default — the same
  convention `texlive` already uses. **The sweeper and `seq` must be fully testable on
  SQLite**, and they are the bulk of this phase's logic. A phase whose only proof needs
  a database nobody runs is not proven.
- Schema changes need an Alembic revision. **Never `create_all`.** DBOS's own tables live
  in schema `dbos` and are migrated by `DBOS.migrate`, not by us.
- All config through `Settings`; §12 names the fields.
- TDD per task, but **build first and test at the end** for this phase, by request:
  write each piece with its tests, then one verification pass over everything.
- Commit: imperative subject under ~72 chars, body explains WHY. **Never a
  `Co-Authored-By` trailer, a "Generated with Claude Code" line, or any AI attribution.**

### Inherited — do not redefine

| Name | Meaning |
|---|---|
| `run_task(task_id, client, ctx) -> AgentTask` | Phase 3's entry point. Returns a task with `finished_at` set on every path. |
| `TASK_TERMINAL_STATUSES` | `completed`, `rejected`, `failed`, `cancelled`. **`awaiting_review` is NOT terminal** — it is active and holds the project's one slot. |
| `finished_at` | The reliable "this run is over" signal. Branch on it, not on the status tuple, because `awaiting_review` is active but finished. |
| `review_expires_at` | Stamped by `finalise` on entering `awaiting_review`, from `AGENT_REVIEW_TTL_HOURS`. **Already shipped in Phase 3.** |
| `accumulate(session, task)` | Re-totals the transcript onto the task row. Idempotent by construction. |
| The partial unique index | One active task per project, Postgres-only, covering `awaiting_review`. It **stays** — §7's table says so. |

### The debt Phase 3 recorded, which this phase owns

| Item | What to do |
|---|---|
| **`seq` is `max+1`, so a replay writes a second transcript row** | Make it idempotent. `models.py:129`'s comment already states the two options: pass `seq` in as a deterministic input, or upsert on `(task_id, seq)`. Phase 3's `act` replay guard stops the compile's *side effect* but not the row. |
| `AGENT_MAX_CONCURRENT_PER_USER` unenforced | `partition_concurrency` on `user_id`, per §7's table. |
| `run_task`'s catch-all swallows harness errors | Leave it. It is correct for production; tests pin the `halt_reason` prefix. |
| The step-budget halt leaves no `agent_steps` row | §10 edge on a path the fuse should never reach. Record, do not fix. |

---

## Acceptance Tests

**D1. The DBOS schema migrates through Alembic, before Alembic's own revisions.**
`migrations/env.py` calls `DBOS.migrate(system_database_url=…, schema="dbos")` first, so
`DBOS.launch()` finds the schema current. `postgres`.

**D2. Two concurrent `alembic upgrade head` runs do not race.**
The call is serialised with a Postgres **session** advisory lock. Asserted by taking the
lock and observing the second caller wait rather than proceeding. `postgres`.

**D3. `application_version` is a pinned contract constant, not a build identifier.**
Given the constant; then it does not contain a commit SHA, a timestamp, or a version read
from package metadata. A deploy must not change it — §7.0's first move, and the one that
keeps the common case from arising at all.

**D4. A task enqueued and interrupted is recovered, not orphaned.** `postgres`.

**D5. Per-user concurrency is partitioned on `user_id`.**
Given `AGENT_MAX_CONCURRENT_PER_USER = 1` and two queued tasks for one user; then one runs
at a time, and a task for a *different* user is not blocked behind them.

**D6. The sweeper auto-rejects a review past its TTL.**
Given an `awaiting_review` task with `review_expires_at` in the past; then it becomes
`rejected` with a `halt_reason` saying the review expired, its pending overlay rows become
`rejected`, and `finished_at` is set. **The project's files are unchanged** — that is D8.

**D7. A review inside its TTL is untouched.** The common case, and the one a too-eager
`WHERE` breaks.

**D8. Expiry auto-REJECTS, it never auto-accepts.**
Given a review that expires with a pending edit; then `file_snapshots` is unchanged and no
new snapshot exists. Rejecting discards an overlay and changes nothing; accepting
unreviewed edits after a timeout is the behaviour nobody asked for.

**D9. Payload pruning nulls the bulk and keeps the row.**
Given a terminal task older than `AGENT_STEP_PAYLOAD_RETENTION_DAYS`; then every step's
`tool_input`, `tool_output` and `message` are NULL while the **row survives** with `node`,
`tool_name`, all four token counters, `cost_microdollars`, `duration_ms` and timestamps
intact. A redaction, not a delete.

**D10. Pruning spares a non-terminal task and a terminal one inside retention.**
Two separate rows, because the `WHERE` has two conditions and dropping either is silent.

**D11. A stranded non-terminal task is re-enqueued, not failed.**
Regardless of the `application_version` it started under — §7.0's third move. Position
comes from `agent_steps`, so continuing is safe.

**D12. The sweep is idempotent.** Running it twice changes nothing the second time.

**D13. The sweep is safe to run concurrently.** Every statement is a bounded
`UPDATE … WHERE` or `DELETE` — **no read-modify-write**. Asserted structurally: the sweep
must not load a row, decide in Python, and write it back.

**D14. A replayed step does not create a second transcript row.**
Given a step recorded for `(task_id, seq)` and the same step recorded again; then there is
one row. This is the Phase 3 debt, and the test is what makes DBOS recovery safe to
re-run an iteration.

**D15. Suites green.** Full default run passes with **no Postgres and no API key**;
`-m postgres` and `-m texlive` pass when their dependencies are up.

---

## File Structure

| File | Responsibility |
|---|---|
| `backend/src/agent/worker.py` | The DBOS workflow wrapping `run_task`, the queue, `submit`, and `main`. |
| `backend/src/agent/sweeper.py` | One sweep, three jobs. Pure SQL-shaped, no DBOS import. |
| `backend/src/agent/recovery.py` | Finding stranded tasks and re-enqueuing them. |
| `backend/alembic/env.py` | The `DBOS.migrate` hook under an advisory lock. |
| `backend/src/core/config.py` | The §12 fields this phase needs. |
| `backend/src/agent/tools/base.py` | Idempotent `seq` (D14). |

---

## Tasks

| # | Task | Tests | Owns |
|---|---|---|---|
| 1 | Settings, the `DBOS.migrate` hook, `application_version` | D1, D2, D3 | `config.py`, `alembic/env.py` |
| 2 | **The sweeper** — all three jobs | D6–D10, D12, D13 | `sweeper.py` |
| 3 | Idempotent `seq` | D14 | `tools/base.py` |
| 4 | The worker, the queue, recovery | D4, D5, D11 | `worker.py`, `recovery.py` |

Tasks 2, 3 and 4 touch disjoint files and run in parallel. Task 1 is first — Task 4 reads
its settings and its `application_version`.

**The seam this phase has, and who owns it:** Task 4's recovery calls Task 2's sweep.
Phase 3 shipped four things wired to nothing because one-file-per-task left seams
unowned, so Task 4 owns the call and D11 is the **presence** assertion that proves it —
not a test that the sweep function works in isolation.

### Not in this phase

- The HTTP surface, the panel, submit-time spend caps, streaming — Phase 5.
- Step-level replay. ADR 0012: replay granularity is one **iteration**, not one step.
- Any `PostgresSaver` or LangGraph checkpointer. Two state stores could only disagree.
