"""The sweep's third job: putting stranded runs back on the queue.

The other two jobs are pure SQL and live in `sweeper.py`, which imports no
DBOS. This file is the seam between them -- it runs one sweep and enqueues
whatever `stranded_tasks` hands back, which is the only part of the sweep that
needs the queue.

A stranded task is **re-enqueued, never failed.** It is non-terminal because
the process died between its row being written and the enqueue landing, or
because its `application_version` no longer matches -- and in neither case is
the run itself in trouble. Its position is `agent_steps` plus the counters on
`agent_tasks`, so continuing is safe regardless of which version started it
(§7.0). Failing it would throw away work a worker can still finish.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

from sqlmodel import Session, select

from src.agent.models import AgentTask
from src.agent.sweeper import sweep
from src.agent.worker import enqueue_task
from src.core.config import Settings, get_settings
from src.db.session import get_engine

logger = logging.getLogger(__name__)


def recover_stranded(
    session: Session,
    task_ids: Sequence[int],
    *,
    enqueue: Callable[[int, int], object] = enqueue_task,
) -> list[int]:
    """Enqueue each stranded task under its owner's partition key.

    The owner is read back from the row rather than carried along, because
    `partition_concurrency` is partitioned on `user_id` and an enqueue with the
    wrong key would charge one user's run against another user's slot.

    Enqueuing is idempotent per task (the workflow id is derived from the task
    id), so a task that turns out to be running already costs one no-op rather
    than a second concurrent run. That is what lets this be called on every
    sweep, and what makes two workers sweeping at once harmless.
    """
    if not task_ids:
        return []

    owners = session.exec(
        select(AgentTask.id, AgentTask.user_id)
        .where(AgentTask.id.in_(list(task_ids)))
        .order_by(AgentTask.id)
    ).all()

    recovered: list[int] = []
    for task_id, user_id in owners:
        # Per task, not per sweep: one task whose enqueue fails must not stop
        # the rest of the batch being recovered.
        try:
            enqueue(task_id, user_id)
        except Exception:
            logger.exception("could not re-enqueue stranded agent task %s", task_id)
            continue
        recovered.append(task_id)

    if recovered:
        logger.info("re-enqueued %s stranded agent task(s): %s",
                    len(recovered), recovered)
    return recovered


def sweep_once(
    settings: Settings | None = None,
    *,
    enqueue: Callable[[int, int], object] = enqueue_task,
) -> dict:
    """One pass of §7.1: expire reviews, prune payloads, re-enqueue stranded.

    One transaction for the two write jobs, committed before anything is
    enqueued: a run that starts and immediately re-reads its row must not see a
    sweep that has not landed yet.
    """
    settings = settings or get_settings()
    with Session(get_engine(settings)) as session:
        result = sweep(session, settings)
        session.commit()
        result["recovered"] = recover_stranded(
            session, result["stranded"], enqueue=enqueue)
    return result
