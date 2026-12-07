"""Work directories are reaped, so the disk stops growing for ever.

Fixtures are built here rather than imported, for the reason
`tests/unit/agent/test_sweeper.py` gives: pytest conftest scoping is
per-directory. The shape is that module's -- a file-backed SQLite engine
through `init_db`, popped from `_engines` on teardown, carrying its own
`Settings` so a test can point `compile_work_dir` at `tmp_path`.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlmodel import Session

from src.agent.models import (
    TASK_AWAITING_REVIEW,
    TASK_COMPLETED,
    TASK_RUNNING,
    AgentTask,
)
from src.compiles.service import purge_stale_work_dirs
from src.core.config import Settings
from src.core.security import utc_now
from src.db.session import _engines, get_engine, init_db
from src.projects.models import Project


@pytest.fixture()
def fx(tmp_path: Path):
    from src.auth.models import User
    from src.auth.utils import hash_password

    url = f"sqlite:///{(tmp_path / 'purge.db').as_posix()}"
    work = tmp_path / "work"
    work.mkdir()
    settings = Settings(database_url=url, compile_work_dir=str(work))
    init_db(settings)
    engine = get_engine(settings)
    with Session(engine) as session:
        user = User(name="P", email="purge@example.com",
                    password_hash=hash_password("password123"))
        session.add(user); session.commit(); session.refresh(user)
        project = Project(name="P", user_id=user.id)
        session.add(project); session.commit(); session.refresh(project)
        yield settings, session, user.id, project.id
    engine = _engines.pop(url, None)
    if engine is not None:
        engine.dispose()


def _task(session: Session, user_id: int, project_id: int, status: str,
          *, finished_days_ago: float | None = None) -> AgentTask:
    finished_at = (
        None if finished_days_ago is None
        else utc_now() - timedelta(days=finished_days_ago)
    )
    task = AgentTask(project_id=project_id, user_id=user_id, prompt="p",
                     mode="review", status=status, max_iterations=25,
                     max_compiles=20, max_tokens=2_000_000,
                     finished_at=finished_at)
    session.add(task); session.commit(); session.refresh(task)
    return task


def _dir(settings: Settings, name: str) -> Path:
    path = Path(settings.compile_work_dir) / name
    path.mkdir(parents=True)
    (path / "main.aux").write_text("x", encoding="utf-8")
    return path


def test_an_agent_work_dir_past_retention_is_removed(fx):
    settings, session, user_id, project_id = fx
    task = _task(session, user_id, project_id, TASK_COMPLETED,
                 finished_days_ago=settings.agent_step_payload_retention_days + 1)
    work = _dir(settings, f"agent-{task.id}")

    assert purge_stale_work_dirs(session, settings) == 1
    assert not work.exists()


def test_a_running_agents_work_dir_is_kept(fx):
    """The one case that must never be wrong: a live run's directory."""
    settings, session, user_id, project_id = fx
    running = _task(session, user_id, project_id, TASK_RUNNING)
    work = _dir(settings, f"agent-{running.id}")

    assert purge_stale_work_dirs(session, settings) == 0
    assert work.exists()


def test_an_old_awaiting_review_work_dir_is_kept(fx):
    """Non-terminal but stamped, which is the case age alone gets wrong.

    `finalise` stamps `finished_at` on the way INTO the review, so an
    `awaiting_review` task has one while still being a live run the user can
    accept. With the sweeper stopped that stamp can age past retention, and
    purging on age alone would delete the directory under a pending review.
    """
    settings, session, user_id, project_id = fx
    task = _task(session, user_id, project_id, TASK_AWAITING_REVIEW,
                 finished_days_ago=settings.agent_step_payload_retention_days + 1)
    work = _dir(settings, f"agent-{task.id}")

    assert purge_stale_work_dirs(session, settings) == 0
    assert work.exists()


def test_a_recently_finished_agents_work_dir_is_kept(fx):
    """Terminal is not enough: the log endpoint still resolves paths against it."""
    settings, session, user_id, project_id = fx
    task = _task(session, user_id, project_id, TASK_COMPLETED,
                 finished_days_ago=1)
    work = _dir(settings, f"agent-{task.id}")

    assert purge_stale_work_dirs(session, settings) == 0
    assert work.exists()


def test_a_terminal_task_with_no_finished_at_is_kept(fx):
    """Cannot exist -- every exit stamps it -- so treat one as a live run."""
    settings, session, user_id, project_id = fx
    task = _task(session, user_id, project_id, TASK_COMPLETED)
    work = _dir(settings, f"agent-{task.id}")

    assert purge_stale_work_dirs(session, settings) == 0
    assert work.exists()


def test_an_agent_work_dir_whose_task_is_gone_is_removed(fx):
    """Deleting the task leaves the directory with nobody to outlive."""
    settings, session, _user_id, _project_id = fx
    work = _dir(settings, "agent-4242")

    assert purge_stale_work_dirs(session, settings) == 1
    assert not work.exists()


def test_a_live_projects_work_dir_is_kept(fx):
    """It IS the latexmk cache -- removing it is a 7s rebuild back to 36s."""
    settings, session, _user_id, project_id = fx
    work = _dir(settings, str(project_id))

    assert purge_stale_work_dirs(session, settings) == 0
    assert work.exists()


def test_a_deleted_projects_work_dir_is_removed(fx):
    """No row means no project, and the rebuild it was warming cannot happen."""
    settings, session, _user_id, _project_id = fx
    work = _dir(settings, "9999")

    assert purge_stale_work_dirs(session, settings) == 1
    assert not work.exists()


def test_an_unrecognised_entry_is_left_alone(fx):
    """Only names this module writes are understood; the rest is not its business."""
    settings, session, _user_id, _project_id = fx
    stray = _dir(settings, "agent-not-a-number")
    loose = Path(settings.compile_work_dir) / "README"
    loose.write_text("x", encoding="utf-8")

    assert purge_stale_work_dirs(session, settings) == 0
    assert stray.exists() and loose.exists()


def test_a_missing_work_root_is_not_an_error(fx):
    """A worker that has never compiled has no directory to scan."""
    settings, session, _user_id, _project_id = fx
    Path(settings.compile_work_dir).rmdir()

    assert purge_stale_work_dirs(session, settings) == 0
