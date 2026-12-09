"""Phase 3's `run_task`, made durable: the DBOS workflow, the queue, `main`.

DBOS is a **library in this process**, not a server: it writes to Lumen's own
Postgres in schema `dbos`, and it is used for three things only -- durable work
handoff, per-user concurrency, and triggering recovery after a process death.
It is deliberately NOT used for step-level replay (ADR 0012). Replay
granularity is one ITERATION, not one step, and a resumed run rebuilds its
position from `agent_tasks` and `agent_steps`, which are already the system of
record because the transcript and reversibility requirements demanded it.

That choice is what makes `APPLICATION_VERSION` safe to pin, and pinning it is
what keeps a deploy from orphaning a run -- see the constant's own comment.

`run_task` is unchanged and unwrapped underneath: it was left a plain function
in Phase 3 precisely so this file could be the only thing that knows DBOS
exists.
"""
from __future__ import annotations

import logging
import time

from dbos import (
    DBOS,
    DBOSClient,
    DBOSConfig,
    EnqueueOptions,
    Queue,
    SetEnqueueOptions,
    SetWorkflowID,
    WorkflowHandle,
)
from sqlmodel import Session

# `_fail` and not a copy of it: it already guards on `finished_at` rather than
# on the status tuple, which is the one subtlety here (`awaiting_review` is
# finished but ACTIVE, so a status check would overwrite a finished review with
# `failed`). Two copies of that guard would be one copy too many.
from src.agent.catalog import settings_for_model
from src.agent.graph import _fail, run_task
from src.agent.graph.model import build_client
from src.agent.models import TASK_TERMINAL_STATUSES, AgentTask
from src.agent.tools.base import ToolContext
from src.core.config import Settings, get_settings
from src.db.session import get_engine

logger = logging.getLogger(__name__)

if __name__ == "__main__":  # pragma: no cover - process entrypoint
    # `python -m src.agent.worker` executes this file under the name `__main__`,
    # and `main()` then imports `src.agent.recovery`, which imports
    # `src.agent.worker` -- loading this same file a SECOND time under its real
    # name and running `@DBOS.workflow` again. On `dbos==3.7.0` that logs
    # "Duplicate registration of function 'run_agent_task'" and leaves two
    # function objects behind one workflow name, of which DBOS keeps one.
    #
    # So the `__main__` copy stops HERE and hands over to the real module, which
    # is then the only thing that ever defines the workflow. The guard is at the
    # top of the file rather than the bottom deliberately: by the bottom the
    # decorator has already run, and nothing done afterwards can unregister it.
    from src.agent.worker import main as _main

    raise SystemExit(_main())

# The workflow CONTRACT this process implements -- never a build identifier.
#
# DBOS only recovers workflows whose `application_version` matches the running
# process, and that guarantee exists to protect step replay: it stops a new
# build resuming a workflow whose recorded step sequence it no longer matches.
# This design does not honour a step-replay contract (ADR 0012), so the
# guarantee protects nothing here -- while on one self-hosted server it does
# real harm, because a deploy mid-run would leave the workflow PENDING with
# nobody coming for it and no old instance to drain to. That looks healthy,
# which is worse than a failure.
#
# So it is a constant. A commit SHA, a build timestamp, or a version read from
# package metadata would each change on every deploy and re-arm the trap. Bump
# this BY HAND and only when the workflow's own signature changes -- and even
# then recovery still continues in-flight runs, because the sweeper re-enqueues
# a non-terminal task regardless of the version it started under (§7.0).
APPLICATION_VERSION = "agent-task-contract-1"

DBOS_APP_NAME = "lumen-agent"
# DBOS's own tables live here, migrated by `DBOS.migrate` from alembic/env.py.
DBOS_SYSTEM_SCHEMA = "dbos"
QUEUE_NAME = "agent_tasks"
WORKFLOW_NAME = "run_agent_task"

HALT_WORKER = "worker: the run could not be started ({error})"


def dbos_config(settings: Settings) -> DBOSConfig:
    """DBOS pointed at Lumen's database, with migrations already done.

    `run_migrations` is off because `alembic/env.py` calls `DBOS.migrate` under
    an advisory lock before Alembic's own revisions, so by the time this process
    launches the schema is current. Letting `launch()` migrate as well would put
    DDL back outside Alembic, which `CLAUDE.md` forbids, and race a concurrent
    `alembic upgrade head`.
    """
    return {
        "name": DBOS_APP_NAME,
        "system_database_url": settings.database_url,
        "dbos_system_schema": DBOS_SYSTEM_SCHEMA,
        "application_version": APPLICATION_VERSION,
        "run_migrations": False,
    }


def register_queue(settings: Settings) -> Queue:
    """The agent queue, with per-user concurrency partitioned on `user_id`.

    `partition_concurrency` is the whole of §6.1's per-user limit: the previous
    design was a per-user filter inside a hand-rolled `FOR UPDATE SKIP LOCKED`
    claim query, and this replaces it with a queue setting. The partition key is
    supplied per enqueue by `enqueue_task`.

    No global `concurrency`, deliberately. A global cap would make one user's
    queued run hold the only slot and block every other user behind it, which is
    precisely the behaviour partitioning exists to avoid. The partition limit
    already bounds any single user.
    """
    return DBOS.register_queue(
        QUEUE_NAME,
        partition_concurrency=settings.agent_max_concurrent_per_user,
    )


def workflow_id_for(task_id: int) -> str:
    """One workflow per task, derived from the task id.

    Deterministic so that enqueuing is IDEMPOTENT: recovery re-enqueues any
    non-terminal task without first asking DBOS whether one is already in
    flight, and a collision on this id returns the existing handle rather than
    starting a second run of the same task. That removes both a round trip and
    the race between checking and enqueuing -- two sweeps running at once
    cannot produce two concurrent runs of one task.
    """
    return f"agent-task-{task_id}"


@DBOS.workflow(name=WORKFLOW_NAME)
def run_agent_task(task_id: int) -> None:
    """One durable run. Takes an id, not a context: arguments are serialised.

    Returns nothing. The workflow's value is the `agent_tasks` row it leaves
    behind, and handing DBOS a SQLModel instance to serialise would make the
    row's shape part of the queue's payload format for no gain.
    """
    settings = get_settings()
    engine = get_engine(settings)

    with Session(engine) as session:
        task = session.get(AgentTask, task_id)
        if task is None or task.status in TASK_TERMINAL_STATUSES:
            # Deleted, or cancelled while it sat in the queue. Not an error:
            # `observe` would only halt on the same row a moment later.
            logger.info("agent task %s is already finished; nothing to run", task_id)
            return
        task.workflow_id = DBOS.workflow_id
        # Recorded to trace a run back to the code that ran it -- NOT to gate
        # recovery. §7.0: nothing about continuing a run reads this column.
        task.workflow_version = APPLICATION_VERSION
        session.add(task)
        session.commit()

        # The model is read off the ROW, not off settings, and it is read HERE
        # -- this is the one place the user's choice becomes the model the run
        # actually talks to. `settings_for_model` moves the name and both
        # prices together, so nothing downstream can send one model's request
        # while billing at another's rate.
        settings = settings_for_model(settings, task.model)

        ctx = ToolContext(
            task_id=task_id,
            project_id=task.project_id,
            user_id=task.user_id,
            # A factory: the compile tool blocks for minutes and must not hold
            # a pooled connection while it waits.
            session_factory=lambda: Session(engine),
            settings=settings,
        )

    try:
        client = build_client(settings)
    except Exception as error:  # noqa: BLE001
        # A missing ANTHROPIC_API_KEY is the likely one, and letting it escape
        # would be the expensive kind of failure: the workflow would land in
        # DBOS's ERROR state, and because the workflow id is deterministic every
        # later re-enqueue would return that same errored handle. The task row
        # would sit non-terminal for ever, holding the project's one active
        # slot, and fixing the key would not release it. Failing the row instead
        # says so in the panel and frees the project.
        logger.exception("agent task %s could not start", task_id)
        _fail(task_id, ctx, HALT_WORKER.format(
            error=f"{type(error).__name__}: {error}"))
        return

    # `run_task` has its own catch-all and returns a finished row on every path,
    # so there is nothing left here to guard.
    # ponytail: an exception from DBOS itself (not from the run) still lands the
    # workflow in ERROR, where the deterministic id stops a retry. Upgrade path
    # is DBOS.fork_workflow; it needs a reason to exist first.
    run_task(task_id, client, ctx)


def enqueue_task(task_id: int, user_id: int) -> WorkflowHandle[None]:
    """Hand one task to the queue. Idempotent per task id.

    `queue_partition_key` is the user, which is what makes
    `partition_concurrency` a PER-USER limit rather than a global one. It is set
    here and not on the queue because it is a property of the work, not of the
    queue.
    """
    queue = DBOS.retrieve_queue(QUEUE_NAME)
    if queue is None:
        raise RuntimeError(
            f"The {QUEUE_NAME!r} queue is not registered. "
            "Call register_queue(settings) before DBOS.launch().")
    with SetWorkflowID(workflow_id_for(task_id),
                       workflow_id_reuse_policy="return-existing"), \
            SetEnqueueOptions(queue_partition_key=str(user_id)):
        return queue.enqueue(run_agent_task, task_id)


# One client per process, built on first use. It holds a small connection pool
# to the system database, so building one per submit would be a pool per
# request. None until then: the worker never touches this path.
_client: DBOSClient | None = None


def client_enqueue_task(task_id: int, user_id: int) -> str:
    """Hand one task to the queue from a process that never launched DBOS.

    `enqueue_task` above needs a launched DBOS, and only the worker launches
    one: called in the API it raises "No DBOS was created yet", which submit
    then swallowed -- so the sweep's stranded re-enqueue was the only thing
    that had ever started a run, and a submit waited up to a whole
    `AGENT_SWEEP_INTERVAL_SECONDS` to begin (measured: 3m36s and 2m19s).

    `DBOSClient` is DBOS's supported answer to exactly this shape -- enqueue
    from a web server, execute in a worker. It talks only to the system
    database and registers no workflow code, so the API writes the queue row
    without hosting a runtime: nothing here launches DBOS, claims an executor
    id, polls the queue or recovers a workflow.

    Two options are load-bearing and neither is the client's default:

    - `app_version` is pinned to this module's `APPLICATION_VERSION`. Left
      unset the row's version is NULL, which the queue poller dequeues only
      while the running version happens to be the latest registered one.
    - `workflow_id` is `workflow_id_for(task_id)` under the same
      "return-existing" policy the in-process enqueue uses, which is what keeps
      an enqueue here and a later sweep re-enqueue from producing two runs of
      one task.
    """
    global _client
    if _client is None:
        settings = get_settings()
        # Connects on construction, so a failure surfaces to `_enqueue`'s
        # swallow-and-log rather than being cached as a broken client.
        _client = DBOSClient(
            system_database_url=settings.database_url,
            dbos_system_schema=DBOS_SYSTEM_SCHEMA,
            application_name=DBOS_APP_NAME,
        )
    options: EnqueueOptions = {
        "workflow_name": WORKFLOW_NAME,
        "queue_name": QUEUE_NAME,
        "workflow_id": workflow_id_for(task_id),
        "workflow_id_reuse_policy": "return-existing",
        "app_version": APPLICATION_VERSION,
        "queue_partition_key": str(user_id),
    }
    return _client.enqueue(options, task_id).workflow_id


def close_client() -> None:
    """Dispose this process's `DBOSClient`, if one was ever built.

    `DBOSClient` connects on construction and holds a pool of roughly five
    connections to the system database, so the one built above outlives every
    request that caused it and sits idle until the process dies. On a single
    self-hosted server that is five connections of Postgres's hundred held by an
    API that may never enqueue again. `src.main` calls this from its shutdown
    hook.

    A no-op when nothing enqueued, which is the worker's case: it launches a
    full DBOS runtime and never touches `client_enqueue_task`, so there is
    nothing here for it to close and this must not be what opens one.

    The global is cleared BEFORE `destroy()` runs. A destroy that raises would
    otherwise leave a half-torn-down client cached as the one every later
    enqueue reuses -- a worse failure than the leak, because it is permanent.
    """
    global _client
    if _client is None:
        return
    client, _client = _client, None
    client.destroy()


def start(settings: Settings | None = None) -> Settings:
    """Bring DBOS up: configure, launch, THEN register the queue.

    The order is not cosmetic, and it is the opposite of what this function
    tried first. On `dbos==3.7.0` `DBOS.register_queue` is a runtime step: it
    persists the queue's configuration to the system database and returns a
    `Queue` reflecting what was stored. Called before `launch()` it raises
    "System database accessed before DBOS was launched", so every call to
    `start()` died on its second line.

    Registering after `launch()` is therefore not a compromise but the designed
    usage -- the poller reads the `queues` table rather than an in-process
    registry, which is also why `on_conflict` exists: each restart re-registers
    the same queue and updates the stored config.

    `launch()` is also what scans for incomplete workflows left by a dead
    process and recovers them, so a queue registered immediately after it is
    in place before any recovered workflow can be dequeued.
    """
    settings = settings or get_settings()
    DBOS(config=dbos_config(settings))
    DBOS.launch()
    register_queue(settings)
    return settings


def main() -> None:  # pragma: no cover - process entrypoint
    """The agent worker: DBOS consumes the queue, this loop runs the sweep.

    The loop does not poll for work -- DBOS's queue does that on its own
    threads. All this thread does is the periodic sweep of §7.1, which is why
    its only interval is `agent_sweep_interval_seconds`.
    """
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = start()
    logger.info(
        "agent worker started, version=%s, per-user concurrency=%s",
        APPLICATION_VERSION, settings.agent_max_concurrent_per_user)

    # Imported here, not at module import: a worker that cannot sweep should
    # still run tasks.
    from src.agent.recovery import sweep_once

    while True:
        try:
            sweep_once(settings)
        except Exception:
            logger.exception("agent sweep failed")
        time.sleep(settings.agent_sweep_interval_seconds)

# No `if __name__ == "__main__"` down here. It is at the TOP of this file, above
# the `@DBOS.workflow` decorator, which is the only place it can prevent the
# double registration `-m` would otherwise cause.
