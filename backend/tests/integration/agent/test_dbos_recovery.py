"""What DBOS itself does: recovery (D4) and per-user partitioning (D5).

`postgres`-marked and deselected by default. DBOS runs on nothing but Postgres,
and the rest of this phase is deliberately provable without one -- so these are
the only tests in it that need a database to be up.

    export LUMEN_TEST_POSTGRES_URL=postgresql://...   # a THROWAWAY database
    pytest -m postgres

The URL must be a database you do not mind migrating and writing to: the
fixture runs the full migration history against it, which includes
`DBOS.migrate` creating schema `dbos`. For Lumen's own compose Postgres, which
is not published to the host, read the container's own value:

    docker compose exec backend printenv POSTGRES_CONNECTION_STRING

and swap the host for the container's IP.

The model is stubbed, not the queue. `build_client` and `run_task` are replaced
so nothing calls Anthropic; everything between the enqueue and the call --
durable handoff, the partition key, the version, recovery -- is real.
"""
from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator

import pytest
from sqlmodel import Session

from src.agent import recovery, worker
from src.agent.models import TASK_QUEUED, TASK_RUNNING, AgentTask
from src.auth.models import User
from src.auth.utils import hash_password
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.projects.models import Project

pytestmark = pytest.mark.postgres

RUN_TIME_SECONDS = 2.0


@pytest.fixture(scope="module")
def dbos_settings() -> Iterator[Settings]:
    """A launched DBOS over a real Postgres. One per module: DBOS is a singleton.

    `start()` is the production path -- configure, register the queue, launch --
    so a queue registered in the wrong order or a config DBOS rejects fails
    here rather than in production.
    """
    url = os.environ.get("LUMEN_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("set LUMEN_TEST_POSTGRES_URL to a throwaway Postgres database")

    settings = Settings(database_url=url)
    init_db(settings)
    worker.start(settings)

    yield settings

    from dbos import DBOS

    DBOS.destroy()
    engine = _engines.pop(url, None)
    if engine is not None:
        engine.dispose()


@pytest.fixture()
def owner(dbos_settings: Settings):
    """A user and two projects, cleaned up afterwards.

    Two projects because the partial unique index allows one ACTIVE task per
    project, and D5 needs one user with two live tasks.
    """
    engine = get_engine(dbos_settings)
    created: list[tuple[int, list[int]]] = []
    with Session(engine) as session:
        def _make(email: str, projects: int = 1) -> tuple[int, list[int]]:
            user = User(name="O", email=email,
                        password_hash=hash_password("password123"))
            session.add(user)
            session.commit()
            session.refresh(user)
            project_ids = []
            for index in range(projects):
                project = Project(name=f"P{index}", user_id=user.id)
                session.add(project)
                session.commit()
                session.refresh(project)
                project_ids.append(project.id)
            created.append((user.id, project_ids))
            return user.id, project_ids

        yield _make

    # Deleting the owner is enough: `agent_tasks.user_id` and `project_id` are
    # both ON DELETE CASCADE, and `agent_steps` cascades from the task.
    with Session(engine) as session:
        for user_id, project_ids in created:
            for project_id in project_ids:
                session.delete(session.get(Project, project_id))
            session.delete(session.get(User, user_id))
            session.commit()


def _task(session: Session, project_id: int, user_id: int,
          status: str = TASK_QUEUED) -> int:
    task = AgentTask(
        project_id=project_id, user_id=user_id, prompt="fix it",
        mode="review", status=status,
        max_iterations=25, max_compiles=20, max_tokens=2_000_000,
    )
    session.add(task)
    session.commit()
    session.refresh(task)
    return task.id


@pytest.fixture()
def recorded_runs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, float, float]]:
    """Every run the workflow performs, as (task_id, started, finished).

    Each takes real time, which is what makes overlap measurable: with an
    instant stub, two runs that DBOS serialised and two it ran at once look
    identical.
    """
    runs: list[tuple[int, float, float]] = []
    lock = threading.Lock()

    def _run(task_id: int, client, ctx) -> None:
        started = time.monotonic()
        time.sleep(RUN_TIME_SECONDS)
        with lock:
            runs.append((task_id, started, time.monotonic()))

    monkeypatch.setattr(worker, "build_client", lambda settings: "client")
    monkeypatch.setattr(worker, "run_task", _run)
    return runs


# --- D4 ---------------------------------------------------------------------

def test_an_interrupted_task_is_recovered_not_orphaned(
        dbos_settings: Settings, owner, recorded_runs,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The gap DBOS's own recovery cannot see.

    DBOS recovers workflows it has a row for. A process that died between the
    `agent_tasks` row being written and the enqueue landing leaves no such row
    -- the task is simply non-terminal, with nobody coming for it, and it holds
    the project's one active slot while looking healthy. The sweep is what
    finds it.
    """
    monkeypatch.setattr(worker, "get_settings", lambda: dbos_settings)
    user_id, (project_id,) = owner("d4@example.com")
    with Session(get_engine(dbos_settings)) as session:
        task_id = _task(session, project_id, user_id, TASK_RUNNING)

    result = recovery.sweep_once(dbos_settings)
    assert task_id in result["recovered"]

    handle = worker.DBOS.retrieve_workflow(worker.workflow_id_for(task_id))
    handle.get_result()

    assert [run[0] for run in recorded_runs] == [task_id]

    status = worker.DBOS.get_workflow_status(worker.workflow_id_for(task_id))
    assert status.status == "SUCCESS"
    # Recorded under the PINNED contract version, so the next deploy's recovery
    # still matches it -- §7.0's first move.
    assert status.app_version == worker.APPLICATION_VERSION
    with Session(get_engine(dbos_settings)) as session:
        assert session.get(AgentTask, task_id).workflow_version == \
            worker.APPLICATION_VERSION


def test_a_second_sweep_does_not_start_a_rival_run(
        dbos_settings: Settings, owner, recorded_runs,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-enqueueing is idempotent, which is what makes it safe every sweep.

    The stub never finalises the task, so it is still non-terminal on the
    second sweep and gets handed to the queue again. The workflow id is derived
    from the task id, so DBOS returns the existing workflow instead of running
    a second, concurrent copy of the same task -- two workers sweeping at once
    are harmless for the same reason.
    """
    monkeypatch.setattr(worker, "get_settings", lambda: dbos_settings)
    user_id, (project_id,) = owner("d4b@example.com")
    with Session(get_engine(dbos_settings)) as session:
        task_id = _task(session, project_id, user_id, TASK_RUNNING)

    recovery.sweep_once(dbos_settings)
    worker.DBOS.retrieve_workflow(worker.workflow_id_for(task_id)).get_result()

    recovery.sweep_once(dbos_settings)
    worker.DBOS.retrieve_workflow(worker.workflow_id_for(task_id)).get_result()

    assert [run[0] for run in recorded_runs] == [task_id]


# --- D5 ---------------------------------------------------------------------

def test_one_user_runs_one_task_at_a_time_and_does_not_block_another(
        dbos_settings: Settings, owner, recorded_runs,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Both halves of D5, in one timing: partitioned, not global.

    A global `concurrency=1` would pass the first assertion and fail the
    second, which is exactly the mistake `partition_concurrency` exists to
    prevent -- so asserting only that one user's runs serialise would not
    distinguish the two.
    """
    monkeypatch.setattr(worker, "get_settings", lambda: dbos_settings)
    # The premise, stated rather than forced: the queue took this limit at
    # launch, and re-registering it here would be testing the fixture.
    assert dbos_settings.agent_max_concurrent_per_user == 1

    busy_user, (first_project, second_project) = owner("d5-busy@example.com", 2)
    other_user, (other_project,) = owner("d5-other@example.com")

    with Session(get_engine(dbos_settings)) as session:
        first = _task(session, first_project, busy_user)
        second = _task(session, second_project, busy_user)
        other = _task(session, other_project, other_user)

    handles = [
        worker.enqueue_task(first, busy_user),
        worker.enqueue_task(second, busy_user),
        worker.enqueue_task(other, other_user),
    ]
    for handle in handles:
        handle.get_result()

    spans = {task_id: (started, finished) for task_id, started, finished in recorded_runs}
    assert set(spans) == {first, second, other}

    # Partitioned on the USER, which is what makes the limit per-user. A missing
    # key would make it global and both timings below would still look right on
    # a quiet queue.
    for task_id, expected in ((first, busy_user), (second, busy_user),
                              (other, other_user)):
        status = worker.DBOS.get_workflow_status(worker.workflow_id_for(task_id))
        assert status.queue_partition_key == str(expected)

    def _overlaps(left: int, right: int) -> bool:
        return (spans[left][0] < spans[right][1]
                and spans[right][0] < spans[left][1])

    # One at a time for the busy user.
    assert not _overlaps(first, second)
    # And the other user is not stuck behind either of them.
    assert _overlaps(other, first) or _overlaps(other, second)
