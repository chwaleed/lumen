# ADR 0012: DBOS for durability, but not for step replay

**Status:** Accepted
**Builds on** [ADR 0011](0011-postgres-as-the-compile-queue.md), which made the same
one-source-of-truth argument about the compile queue.
**Applies to** the automated agent, `docs/superpowers/specs/2026-11-29-automated-agent-design.md`.

## Context

An agent run is minutes of wall-clock across dozens of model calls, so it has to survive a
worker restart without starting over. Compilation solved its version of this with a plain
`compile_jobs` row and wall-clock staleness, which is enough for a 36-second job and is not
enough here: an agent run has to resume mid-way, not be re-run from the beginning.

The first draft of the agent design hand-rolled that: claim with `FOR UPDATE SKIP LOCKED`, a
lease with a fencing epoch, a heartbeat on a separate thread because the `compile` tool blocks
for up to 420 s inside one node, abort-on-rejected-heartbeat, and a re-claim delay longer than
the heartbeat timeout. Four rules, all of them load-bearing, for the single reason that
eliminating two workers on one task is impossible and the goal is containment.

That is a known-hard thing to write. `langgraph#7417` is the same bug class shipped by people
who do this for a living: tool calls over ~180 s silently re-dispatched **while still
running**, caused by a hardcoded non-configurable 120-second heartbeat. Open six months, 83
comments, no maintainer reply, reporter gone.

**DBOS Transact** removes the need to write it. It is a library rather than a server — it runs
in the worker's own process and keeps its state in Lumen's existing Postgres under a separate
`dbos` schema. Durable enqueue, `partition_concurrency` for the per-user ceiling the design
needs anyway, and on a single node it scans for incomplete workflows at startup rather than
waiting for a lease to lapse. Deployment is one server, which is exactly the configuration
that recovery is automatic in.

It arrives with two costs, both verified in the documentation rather than assumed.

**`DBOS.launch()` migrates its own system schema**, racing `migrations/env.py`. This is the
same trap `langgraph`'s `checkpointer.setup()` has, and ADR 0002 already put migrations at
startup through Alembic specifically so there is one place schema changes happen.

**DBOS only recovers workflows whose `application_version` matches the running process.** That
is a safety feature: it stops a new build resuming a workflow whose step sequence it no longer
matches. On DBOS Cloud, old instances are kept alive to drain. **On one self-hosted server
there is nothing to drain to.** Deploy while a run is in flight and the new process will not
pick it up — and an unrecovered workflow sits `PENDING` with nobody coming for it, which is
worse than failing, because it looks healthy. For this project, pushing a fix while a run is
going is a Tuesday. A third-party `dbos-monitor` project exists to hunt exactly these orphans.

The tempting mitigation is discipline: pin `application_version` by hand and remember not to
bump it. That leaves the trap armed, waiting for the first person who lets it default.

## Decision

**Adopt DBOS Transact for durable queueing, per-user concurrency and recovery triggering.
Do not depend on its step-level replay.**

The agent's system of record stays where the design already put it: `agent_tasks` for status,
counters and snapshotted ceilings, `agent_steps` as the append-only transcript with
`(task_id, seq)` unique, and `agent_file_edits` as the overlay. Everything needed to resume a
run is in those three tables **by design**, because the transcript requirement and the
reversibility requirement already demanded it.

Four consequences of that, which together are the decision:

1. **Resume rebuilds from our tables, not from DBOS step results.** The workflow reads
   `agent_steps` and `agent_tasks` and continues. Replay granularity is therefore one
   iteration, not one step.
2. **`application_version` is pinned to a constant workflow-contract string**, never a build
   identifier. A deploy does not change it, so a deploy cannot orphan a run.
3. **The sweeper may re-enqueue any non-terminal task, whatever version it started under.**
   This is the part that disarms the trap rather than avoiding it: version matching exists to
   protect a step-replay contract, and we are not honouring one, so a mismatch is harmless.
   Even if the version is bumped deliberately, in-flight runs continue.
4. **`DBOS.migrate(system_database_url=..., schema="dbos")` runs from `migrations/env.py`**,
   before Alembic's own revisions, serialised with a Postgres session advisory lock so two
   concurrent `alembic upgrade head` runs cannot race. `DBOS.launch()` then finds the schema
   current and migrates nothing.

## Consequences

- **Both costs are neutralised rather than managed.** The migration race is handled at the one
  place migrations already happen. The version trap stops being a trap, because nothing
  depends on the guarantee it protects.
- **The lease, the fencing epoch, `claimed_by`, `lease_expires_at`, the off-thread heartbeat
  and its four rules are all deleted** from the design. So is the claim query. That is the
  hardest and least-testable part of the previous draft gone, replaced by a library's
  responsibility.
- **An open spike dissolves.** Whether LangGraph's executor fast-forwards correctly under
  DBOS step replay stops mattering, because there is no step replay to be deterministic
  under. LangGraph keeps running the cycle; DBOS guarantees the cycle gets run.
- **We give up DBOS's headline feature.** Completed steps re-run after a crash rather than
  returning recorded results. Concretely: a crash mid-iteration costs **one wasted model
  call**. It cannot cost a duplicated side effect, because `(task_id, seq)` makes a replayed
  step a no-op and the `compile` tool checks for an existing compile at the same
  `(iteration, tool_args_sha256)` before enqueuing another.
- **One source of truth**, which is the argument ADR 0011 made and the reason that ADR
  rejected Redis. A second store could only disagree.
- Still ours to write: the sweeper, because DBOS cleans up its own tables but not abandoned
  reviews or step payloads.

**What would have to change for this to be wrong.** Two things, and both are measurable
rather than matters of taste:

- **If one iteration became expensive enough that re-running it on a crash is unacceptable.**
  At the design's ceilings an iteration is one model call plus a compile. If iterations grew
  to dollars each, step-level replay would start earning its keep and the clamp would be to
  adopt it for the model call specifically. Measure the per-iteration cost from the telemetry
  the design already records before changing anything.
- **If deployment stopped being a single server.** Automatic recovery at startup is a
  single-node behaviour; a distributed deployment needs coordination to decide who recovers
  what, and at that point version matching is protecting something real.
