"""The worker's wiring, proved without Postgres.

DBOS needs Postgres, so what DBOS *does* is pinned in
`tests/integration/agent/test_dbos_recovery.py` behind the `postgres` marker.
What is asserted here is everything that does not: the pinned
`application_version` (D3), the queue's partitioning arguments (D5 by
inspection), and that a stranded task actually reaches the queue (D11 by
presence, with the enqueue injected).

D11 is a presence assertion on purpose. Phase 3 shipped four things that were
built, tested and wired to nothing, so the question here is not "does
`stranded_tasks` work" -- that is the sweeper's own suite -- but "does anything
call it and enqueue the result".
"""
from __future__ import annotations

import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import Session

from src.agent import recovery, worker
from src.agent.models import (
    TASK_CANCELLED,
    TASK_QUEUED,
    TASK_RUNNING,
    AgentTask,
)
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db


@pytest.fixture()
def worker_settings(tmp_path: Path):
    url = f"sqlite:///{(tmp_path / 'worker.db').as_posix()}"
    settings = Settings(database_url=url)
    init_db(settings)
    yield settings
    engine = _engines.pop(url, None)
    if engine is not None:
        engine.dispose()


def _seed_owner(session: Session, email: str = "worker@example.com") -> tuple[int, int]:
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    user = User(name="O", email=email, password_hash=hash_password("password123"))
    session.add(user)
    session.commit()
    session.refresh(user)
    project = Project(name="P", user_id=user.id)
    session.add(project)
    session.commit()
    session.refresh(project)
    return user.id, project.id


def _task(session: Session, project_id: int, user_id: int,
          status: str = TASK_QUEUED, model: str = "claude-opus-5") -> AgentTask:
    task = AgentTask(
        project_id=project_id, user_id=user_id, prompt="fix it",
        mode="review", status=status, model=model,
        max_iterations=25, max_compiles=20, max_tokens=2_000_000,
    )
    session.add(task)
    session.commit()
    session.refresh(task)
    return task


# --- D3: the pinned workflow contract ---------------------------------------

def test_application_version_is_a_pinned_contract_string() -> None:
    """It is a literal, and the literal does not move.

    Spelt out rather than compared to itself, because the failure this guards is
    someone replacing it with something that changes per deploy -- which would
    pass any test that merely reads the constant back.
    """
    assert worker.APPLICATION_VERSION == "agent-task-contract-1"


def test_application_version_is_not_a_build_identifier() -> None:
    """No commit SHA and no timestamp in it, by shape.

    DBOS only recovers workflows whose `application_version` matches the running
    process. On one self-hosted server a version that changes per deploy leaves
    a mid-run workflow PENDING with nobody coming for it -- healthy-looking and
    unrecoverable. A constant means the case never arises.
    """
    version = worker.APPLICATION_VERSION
    hexish = [part for part in version.replace("-", " ").replace("_", " ").split()
              if len(part) >= 7 and all(c in "0123456789abcdefABCDEF" for c in part)]
    assert hexish == [], f"{version!r} contains what looks like a commit SHA"

    digits = "".join(c for c in version if c.isdigit())
    assert len(digits) <= 4, f"{version!r} contains what looks like a timestamp"


def test_the_worker_never_reads_a_version_from_anywhere() -> None:
    """The constant is written down, not derived.

    Source-level because that is where the mistake would be made: package
    metadata, a git call or a clock read would each turn the pin back into a
    build identifier, and every one of them still produces a plausible string.
    """
    source = inspect.getsource(worker)
    for forbidden in ("importlib.metadata", "pkg_resources", "__version__",
                      "subprocess", "git rev-parse", "datetime.now",
                      "time.time", "uuid"):
        assert forbidden not in source, f"worker.py reads {forbidden}"


def test_dbos_config_pins_the_version_and_leaves_migrations_to_alembic(
        worker_settings: Settings) -> None:
    config = worker.dbos_config(worker_settings)

    assert config["application_version"] == worker.APPLICATION_VERSION
    assert config["system_database_url"] == worker_settings.database_url
    # DBOS's tables belong in their own schema, migrated by alembic/env.py.
    assert config["dbos_system_schema"] == "dbos"
    assert config["run_migrations"] is False


# --- D5: per-user concurrency, partitioned on user_id -----------------------

def test_the_queue_partitions_concurrency_per_user(
        worker_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """`partition_concurrency` carries AGENT_MAX_CONCURRENT_PER_USER.

    The behavioural half of D5 -- one run at a time for one user, and another
    user not blocked behind them -- needs a real queue and so lives in the
    `postgres` suite. What is checkable here is that the limit is applied as a
    PARTITION limit rather than a global one, which is the difference between
    the two halves.
    """
    captured: dict = {}
    monkeypatch.setattr(worker.DBOS, "register_queue",
                        lambda name, **kwargs: captured.update(name=name, **kwargs))
    monkeypatch.setattr(worker_settings, "agent_max_concurrent_per_user", 3)

    worker.register_queue(worker_settings)

    assert captured["name"] == worker.QUEUE_NAME
    assert captured["partition_concurrency"] == 3


def test_the_queue_sets_no_global_concurrency_cap(
        worker_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """A global cap would reintroduce exactly what partitioning removes.

    With `concurrency=1` one user's queued run holds the only slot and every
    other user waits behind it -- the second half of D5 fails and the first half
    still passes, which is why this is its own assertion.
    """
    captured: dict = {}
    monkeypatch.setattr(worker.DBOS, "register_queue",
                        lambda name, **kwargs: captured.update(kwargs))

    worker.register_queue(worker_settings)

    assert captured.get("concurrency") is None
    assert captured.get("global_concurrency") is None


def test_enqueue_partitions_on_the_user_and_is_idempotent_per_task(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The partition key is the user; the workflow id is the task.

    Read back through DBOS's own context variable rather than by patching the
    `Set*` blocks, so this proves the real options arrive at the real
    `enqueue` -- the partition key is what makes `partition_concurrency` a
    per-user limit, and an enqueue that forgot it would be silently global.
    """
    from dbos._context import get_workflow_start_options

    seen: dict = {}

    class _Queue:
        def enqueue(self, func, *args, **kwargs):
            options = get_workflow_start_options()
            seen["func"] = func
            seen["args"] = args
            seen["partition_key"] = options.queue_partition_key
            seen["assigned_id"] = options.assigned_id
            return "handle"

    monkeypatch.setattr(worker.DBOS, "retrieve_queue", lambda name: _Queue())

    assert worker.enqueue_task(41, user_id=7) == "handle"
    assert seen["args"] == (41,)
    assert seen["partition_key"] == "7"
    assert seen["assigned_id"].workflow_id == worker.workflow_id_for(41)
    # A second enqueue of the same task returns the first workflow instead of
    # starting a rival run of it -- what makes re-enqueueing safe every sweep.
    assert seen["assigned_id"].reuse_policy == "return-existing"


def test_enqueue_refuses_before_the_queue_is_registered(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Rather than returning None and losing the task silently."""
    monkeypatch.setattr(worker.DBOS, "retrieve_queue", lambda name: None)

    with pytest.raises(RuntimeError, match=worker.QUEUE_NAME):
        worker.enqueue_task(1, user_id=1)


# --- D11: a stranded task is re-enqueued, not failed ------------------------

def test_the_sweep_re_enqueues_a_stranded_task(
        worker_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """The seam, asserted by presence: a stranded row in, an enqueue out.

    This is the whole of D11. The sweeper identifies and cannot enqueue (it
    imports no DBOS); the worker enqueues and does not query. If nothing joined
    them, both halves would still pass their own tests and no stranded task
    would ever run again.
    """
    calls: list[tuple[int, int]] = []
    engine = get_engine(worker_settings)
    with Session(engine) as session:
        user_id, project_id = _seed_owner(session)
        task = _task(session, project_id, user_id, TASK_RUNNING)
        task_id = task.id

    result = recovery.sweep_once(worker_settings,
                                 enqueue=lambda t, u: calls.append((t, u)))

    assert calls == [(task_id, user_id)]
    assert result["recovered"] == [task_id]

    with Session(engine) as session:
        # Re-enqueued, NOT failed: the run's position is in `agent_steps`, so a
        # worker can still finish it. Failing it would throw the work away.
        assert session.get(AgentTask, task_id).status == TASK_RUNNING
        assert session.get(AgentTask, task_id).finished_at is None


def test_re_enqueue_uses_each_task_s_own_owner(worker_settings: Settings) -> None:
    """The partition key comes from the row, per task.

    One key for the batch would charge both users' runs against one user's
    slot -- and with a per-user limit of one, silently serialise them.
    """
    calls: list[tuple[int, int]] = []
    with Session(get_engine(worker_settings)) as session:
        first_user, first_project = _seed_owner(session, "one@example.com")
        second_user, second_project = _seed_owner(session, "two@example.com")
        first = _task(session, first_project, first_user, TASK_QUEUED).id
        second = _task(session, second_project, second_user, TASK_RUNNING).id

    recovery.sweep_once(worker_settings, enqueue=lambda t, u: calls.append((t, u)))

    assert sorted(calls) == sorted([(first, first_user), (second, second_user)])


def test_a_terminal_task_is_not_re_enqueued(worker_settings: Settings) -> None:
    """The common case the sweep must leave alone."""
    calls: list[tuple[int, int]] = []
    with Session(get_engine(worker_settings)) as session:
        user_id, project_id = _seed_owner(session)
        _task(session, project_id, user_id, TASK_CANCELLED)

    recovery.sweep_once(worker_settings, enqueue=lambda t, u: calls.append((t, u)))

    assert calls == []


def test_one_failed_enqueue_does_not_strand_the_rest(
        worker_settings: Settings) -> None:
    """A batch is recovered task by task.

    The queue is a network call. One task whose enqueue raises must not leave
    every later task in the batch stranded until the next sweep -- and with a
    per-sweep try/except it would.
    """
    seen: list[int] = []
    with Session(get_engine(worker_settings)) as session:
        first_user, first_project = _seed_owner(session, "one@example.com")
        second_user, second_project = _seed_owner(session, "two@example.com")
        first = _task(session, first_project, first_user, TASK_QUEUED).id
        second = _task(session, second_project, second_user, TASK_RUNNING).id

    def _enqueue(task_id: int, user_id: int) -> None:
        if task_id == first:
            raise RuntimeError("the queue is unreachable")
        seen.append(task_id)

    result = recovery.sweep_once(worker_settings, enqueue=_enqueue)

    assert seen == [second]
    assert result["recovered"] == [second]


# --- the workflow body, under the decorator ---------------------------------

def test_the_workflow_records_the_version_it_ran_under(
        worker_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """`workflow_version` traces a run to the code that ran it.

    Recorded, and never read back to gate recovery -- §7.0's second move. The
    undecorated body is called directly: the decorator needs a launched DBOS,
    which needs Postgres, and the body is what this asserts.
    """
    ran: list[int] = []
    with Session(get_engine(worker_settings)) as session:
        user_id, project_id = _seed_owner(session)
        task_id = _task(session, project_id, user_id, TASK_QUEUED).id

    monkeypatch.setattr("src.core.config.get_settings",
                        lambda: worker_settings)
    monkeypatch.setattr(worker, "get_settings", lambda: worker_settings)
    monkeypatch.setattr(worker, "DBOS", SimpleNamespace(workflow_id="agent-task-1"))
    monkeypatch.setattr(worker, "build_client", lambda settings: "client")
    monkeypatch.setattr(worker, "run_task",
                        lambda task, client, ctx: ran.append(task))

    worker.run_agent_task.__wrapped__(task_id)

    assert ran == [task_id]
    with Session(get_engine(worker_settings)) as session:
        task = session.get(AgentTask, task_id)
        assert task.workflow_version == worker.APPLICATION_VERSION
        assert task.workflow_id == "agent-task-1"


def test_the_workflow_runs_on_the_model_the_row_recorded(
        worker_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """The row's model reaches the Settings the run is handed. §12.

    Without this the picked model was stored and then ignored: the run still
    went to `AGENT_MODEL`, and the panel showed a choice that changed nothing.
    Asserted on the ToolContext the graph is actually given, because that is
    the object the request builder reads -- and the PRICES are asserted with
    it, since a run billed at the wrong model's rate is the other half of the
    same mistake.
    """
    seen: list = []
    with Session(get_engine(worker_settings)) as session:
        user_id, project_id = _seed_owner(session)
        task_id = _task(session, project_id, user_id, TASK_QUEUED,
                        model="claude-haiku-4-5").id

    monkeypatch.setattr(worker, "get_settings", lambda: worker_settings)
    monkeypatch.setattr(worker, "DBOS", SimpleNamespace(workflow_id="agent-task-1"))
    monkeypatch.setattr(worker, "build_client", lambda settings: "client")
    monkeypatch.setattr(worker, "run_task",
                        lambda task, client, ctx: seen.append(ctx))

    worker.run_agent_task.__wrapped__(task_id)

    assert len(seen) == 1
    assert seen[0].settings.agent_model == "claude-haiku-4-5"
    assert seen[0].settings.agent_input_cost_per_mtok == 1.00
    assert seen[0].settings.agent_output_cost_per_mtok == 5.00


def test_the_workflow_skips_a_task_that_is_already_terminal(
        worker_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """A task cancelled while it sat in the queue is not run.

    Durable queueing means a cancelled task's enqueue is still delivered. It is
    not an error -- there is simply nothing to do.
    """
    ran: list[int] = []
    with Session(get_engine(worker_settings)) as session:
        user_id, project_id = _seed_owner(session)
        task_id = _task(session, project_id, user_id, TASK_CANCELLED).id

    monkeypatch.setattr(worker, "get_settings", lambda: worker_settings)
    monkeypatch.setattr(worker, "run_task",
                        lambda task, client, ctx: ran.append(task))

    worker.run_agent_task.__wrapped__(task_id)

    assert ran == []


def test_a_worker_that_cannot_build_a_client_fails_the_task(
        worker_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """It fails the ROW rather than the workflow, and that is the point.

    A missing ANTHROPIC_API_KEY raised out of the workflow would land it in
    DBOS's ERROR state, and because the workflow id is derived from the task id
    every later re-enqueue would return that same errored handle. The task would
    hold the project's one active slot for ever and fixing the key would not
    release it. A failed row says what happened and frees the project.
    """
    with Session(get_engine(worker_settings)) as session:
        user_id, project_id = _seed_owner(session)
        task_id = _task(session, project_id, user_id, TASK_QUEUED).id

    monkeypatch.setattr(worker, "get_settings", lambda: worker_settings)
    monkeypatch.setattr(worker, "DBOS", SimpleNamespace(workflow_id="agent-task-1"))

    def _no_key(settings):
        raise RuntimeError("ANTHROPIC_API_KEY is not set")

    monkeypatch.setattr(worker, "build_client", _no_key)

    worker.run_agent_task.__wrapped__(task_id)

    with Session(get_engine(worker_settings)) as session:
        task = session.get(AgentTask, task_id)
        assert task.status == "failed"
        assert task.finished_at is not None
        assert task.halt_reason.startswith("worker:")
        assert "ANTHROPIC_API_KEY" in task.halt_reason


# --- B1: submit enqueues from a process that has no DBOS --------------------

def test_submit_enqueues_without_a_launched_dbos(
        worker_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """B1. The API process never launches DBOS, so the in-process enqueue
    always raised `No DBOS was created yet` and `_enqueue` swallowed it -- the
    sweep's stranded re-enqueue was the only thing that ever started a run, and
    a user waited up to `AGENT_SWEEP_INTERVAL_SECONDS` for it (measured: 3m36s).

    Asserted through `service._enqueue`, which is the seam submit calls, so a
    fix that only works when DBOS is launched cannot pass.
    """
    from src.agent import service

    built: list[dict] = []
    sent: list[tuple[dict, tuple]] = []

    class _Client:
        def __init__(self, **kwargs) -> None:
            built.append(kwargs)

        def enqueue(self, options, *args):
            sent.append((options, args))
            return SimpleNamespace(workflow_id=options["workflow_id"])

    monkeypatch.setattr(worker, "DBOSClient", _Client)
    monkeypatch.setattr(worker, "_client", None)
    monkeypatch.setattr(worker, "get_settings", lambda: worker_settings)

    service._enqueue(SimpleNamespace(id=41, user_id=7))

    assert len(sent) == 1, "nothing reached the queue"
    options, args = sent[0]
    assert args == (41,)
    assert options["queue_name"] == worker.QUEUE_NAME
    assert options["workflow_name"] == worker.WORKFLOW_NAME
    # The partition key is what makes `partition_concurrency` per-user.
    assert options["queue_partition_key"] == "7"
    # The same deterministic id the sweep's re-enqueue uses, with the same
    # policy: an enqueue here and a later re-enqueue must not produce two runs.
    assert options["workflow_id"] == worker.workflow_id_for(41)
    assert options["workflow_id_reuse_policy"] == "return-existing"
    # Pinned, not left NULL: the worker dequeues its own version, and a NULL
    # version is only picked up while it happens to be the latest registered.
    assert options["app_version"] == worker.APPLICATION_VERSION

    # One client, pointed at Lumen's own database and DBOS's schema in it.
    assert len(built) == 1
    assert built[0]["system_database_url"] == worker_settings.database_url
    assert built[0]["dbos_system_schema"] == worker.DBOS_SYSTEM_SCHEMA
    assert built[0]["application_name"] == worker.DBOS_APP_NAME


def test_a_client_that_cannot_enqueue_leaves_the_task_for_the_sweep(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The swallow stays. The row is committed and `queued`; raising would turn
    a submit that already succeeded into a 500, and the sweep re-enqueues a
    stranded non-terminal task on its next pass.
    """
    from src.agent import service

    def _unreachable(task_id: int, user_id: int) -> None:
        raise RuntimeError("system database is unreachable")

    monkeypatch.setattr(worker, "client_enqueue_task", _unreachable)

    service._enqueue(SimpleNamespace(id=42, user_id=7))
