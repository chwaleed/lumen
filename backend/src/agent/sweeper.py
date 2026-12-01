"""One sweep, three jobs -- design.md §7.1.

The three look unrelated and are the same job: nothing here cleans up after
itself, and two of the three are states that look healthy while being stuck.

No `dbos` import, deliberately. Everything here is a bounded SQL statement, so
the bulk of Phase 4's logic stays provable on SQLite -- a phase whose only proof
needs a database nobody runs is not proven. The one thing the sweep cannot do
without DBOS is enqueue, so it does not: `stranded_tasks` *identifies* and the
worker's recovery enqueues.

Every write is a single `UPDATE ... WHERE`. Nothing loads a row, decides in
Python and writes it back, which is what makes the sweep safe on several workers
at once: two sweeps racing issue the same bounded statements and the second
matches nothing. The one read is `stranded_tasks`, a pure SELECT that writes
nothing and whose result the caller is expected to enqueue idempotently.

`synchronize_session="fetch"` on every statement, because the default tries to
evaluate the criteria in Python against already-loaded objects, and on SQLite a
`DateTime(timezone=True)` column comes back naive -- comparing it to a tz-aware
`now` raises. Letting the database decide which rows match is both the fix and
the point of the module.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import null, or_, update
from sqlmodel import Session, select

from src.agent.models import (
    EDIT_PENDING,
    EDIT_REJECTED,
    TASK_AWAITING_REVIEW,
    TASK_QUEUED,
    TASK_REJECTED,
    TASK_RUNNING,
    TASK_TERMINAL_STATUSES,
    AgentFileEdit,
    AgentStep,
    AgentTask,
)
from src.core.config import Settings
from src.core.security import utc_now

# Fits String(500), and says what happened rather than that something failed:
# the user left the tab, the overlay was discarded, their files are as they were.
HALT_REVIEW_EXPIRED = (
    "The review expired without a decision, so the pending edits were rejected "
    "and your files were left unchanged."
)

# Non-terminal and NOT waiting on a human: a task in one of these is waiting on
# a worker, so a worker is who should get it back. `awaiting_review` is also
# non-terminal, but handing it to the queue would restart a run the user is
# reading -- job 1 is what rescues that state.
TASK_STRANDED_STATUSES = (TASK_QUEUED, TASK_RUNNING)


def expire_reviews(session: Session, settings: Settings,
                   now: datetime | None = None) -> int:
    """Auto-REJECT reviews past their TTL. D6, D7, D8.

    The asymmetry is the point: rejecting discards an overlay and changes
    nothing, while accepting unreviewed edits after a timeout is the behaviour
    nobody asked for. So this touches `agent_file_edits.status` and never
    `file_snapshots` -- there is no accept path in this module at all.

    The overlay goes first. Rejecting the tasks first would clear the very
    `WHERE` the edits are selected by, and re-reading their ids into Python to
    keep them is exactly the read-modify-write this module does not do.

    `review_expires_at IS NULL` is not "infinitely old" and is left alone: only
    `finalise` enters `awaiting_review` and it always stamps the column, so a
    NULL is a bug to find rather than a run to reject behind the user's back.
    """
    now = now or utc_now()
    expired = select(AgentTask.id).where(
        AgentTask.status == TASK_AWAITING_REVIEW,
        AgentTask.review_expires_at <= now,
    )

    session.execute(
        update(AgentFileEdit)
        .where(AgentFileEdit.task_id.in_(expired),
               AgentFileEdit.status == EDIT_PENDING)
        .values(status=EDIT_REJECTED)
        .execution_options(synchronize_session="fetch")
    )
    # `finished_at` is re-stamped rather than preserved. `finalise` set it on the
    # way into the review, but a run killed between the status write and the
    # stamp leaves it NULL, and a terminal task without one is indistinguishable
    # from a crashed one -- which is what job 3 looks for.
    result = session.execute(
        update(AgentTask)
        .where(AgentTask.status == TASK_AWAITING_REVIEW,
               AgentTask.review_expires_at <= now)
        .values(status=TASK_REJECTED, halt_reason=HALT_REVIEW_EXPIRED,
                finished_at=now)
        .execution_options(synchronize_session="fetch")
    )
    return result.rowcount


def prune_step_payloads(session: Session, settings: Settings,
                        now: datetime | None = None) -> int:
    """Null the bulk of an old terminal task's steps, keep every row. D9, D10.

    A redaction, not a delete. `node`, `tool_name`, the four token counters,
    `cost_microdollars`, `duration_ms` and the timestamps survive, so the audit
    trail and the cost history outlive the truncated file bodies that make
    `agent_steps` grow without bound.

    Two conditions, and dropping either is silent: terminal (an active task's
    transcript is what the run is still reading) and older than the retention
    window. A terminal task whose `finished_at` is NULL is never pruned, and
    cannot exist -- every exit stamps it.

    The third condition is only about writing: it skips rows already redacted,
    so a sweep every five minutes stops rewriting the same rows for ever and the
    returned count means "rows changed" rather than "rows matched".

    `null()` and not Python `None` for the two JSON columns. SQLAlchemy's JSON
    type serialises `None` to the JSON *value* `'null'` -- four bytes the ORM
    reads back as `None`, so the payload looks gone while `IS NOT NULL` still
    matches it. That re-pruned the same rows on every sweep, which is the
    idempotence D12 asks for, failing invisibly behind a passing content check.
    """
    now = now or utc_now()
    cutoff = now - timedelta(days=settings.agent_step_payload_retention_days)
    prunable = select(AgentTask.id).where(
        AgentTask.status.in_(TASK_TERMINAL_STATUSES),
        AgentTask.finished_at < cutoff,
    )

    result = session.execute(
        update(AgentStep)
        .where(AgentStep.task_id.in_(prunable),
               or_(AgentStep.tool_input.is_not(None),
                   AgentStep.tool_output.is_not(None),
                   AgentStep.message.is_not(None)))
        .values(tool_input=null(), tool_output=null(), message=null())
        .execution_options(synchronize_session="fetch")
    )
    return result.rowcount


def stranded_tasks(session: Session, settings: Settings | None = None) -> list[int]:
    """Ids of tasks waiting on a worker that may have none. Task 4 enqueues them.

    Identification only. The sweep cannot tell a live DBOS workflow from a dead
    one without importing DBOS, and it does not need to: enqueuing under the
    task's deterministic workflow id is idempotent, so handing back a task that
    is in fact running is a no-op. That is also what makes this safe to call on
    every sweep without a staleness window to tune.

    Version is deliberately not a filter -- §7.0's third move. DBOS's version
    matching protects a step-replay contract this design does not honour, since
    a task's position is `agent_steps` plus the counters on `agent_tasks`, so a
    mismatch is harmless and a deliberate version bump leaves in-flight runs
    continuing.

    `settings` is unused, and present so the three jobs share one signature and
    the caller can pass it positionally.
    """
    return list(session.exec(
        select(AgentTask.id)
        .where(AgentTask.status.in_(TASK_STRANDED_STATUSES))
        .order_by(AgentTask.id)
    ))


def sweep(session: Session, settings: Settings,
          now: datetime | None = None) -> dict:
    """All three jobs, one clock. Idempotent -- D12.

    One `now` for the whole sweep so the two write jobs cannot disagree about
    where the cutoffs fell. Does not commit: the caller owns the transaction, as
    it does everywhere else in this codebase.
    """
    now = now or utc_now()
    return {
        "reviews_expired": expire_reviews(session, settings, now=now),
        "steps_pruned": prune_step_payloads(session, settings, now=now),
        "stranded": stranded_tasks(session, settings),
    }
