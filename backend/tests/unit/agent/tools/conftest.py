"""The shared fixtures every tool test in Phase 2 is written against.

Each fixture builds its own file-backed SQLite engine and pops it from
`_engines` on teardown, like `tests/unit/agent/test_apply.py`. The suite-wide
`session -> migrated_settings -> settings` chain is deliberately not used: those
fixtures share one cached `get_settings()`, and a tool test that tightens a
ceiling needs a `Settings` nobody else can see.
"""
from pathlib import Path

import pytest
from sqlmodel import Session, select

from src.agent.models import AgentTask, TASK_CANCELLED, TASK_QUEUED
from src.agent.tools.base import ToolContext
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.service import create_file_snapshot


def _nest_entry(session, project_id: int, folder: str, name: str, content: str):
    """Create project_id:/folder/name holding `content`, and return the entry.

    Copied from Phase 1's `test_overlay.py` rather than imported: importlib
    import-mode gives each test tree its own module namespace, and reaching
    across them is what makes one tree's refactor break another's.
    """
    parent = session.exec(
        select(FileEntry).where(
            FileEntry.project_id == project_id,
            FileEntry.name == folder,
            FileEntry.type == "folder",
        )
    ).first()
    if parent is None:
        parent = FileEntry(project_id=project_id, name=folder, type="folder")
        session.add(parent)
        session.commit()
        session.refresh(parent)
    entry = FileEntry(project_id=project_id, name=name, type="file",
                      parent_id=parent.id)
    session.add(entry)
    session.commit()
    session.refresh(entry)
    create_file_snapshot(session, entry.id, content)
    session.commit()
    return entry


@pytest.fixture()
def _nest():
    """The helper above, as a fixture, so test bodies can take it by name."""
    return _nest_entry


@pytest.fixture()
def fixture(tmp_path: Path):
    """(settings, engine, project_id, entry_id, task_id).

    `appendix/intro.tex` shares a basename with `chapters/intro.tex` on purpose:
    that pair is what a tool reporting basenames collapses into one file.
    """
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    url = f"sqlite:///{(tmp_path / 'tools.db').as_posix()}"
    settings = Settings(database_url=url)
    init_db(settings)
    engine = get_engine(settings)

    with Session(engine) as session:
        user = User(name="O", email="tools@example.com",
                    password_hash=hash_password("password123"))
        session.add(user)
        session.commit()
        session.refresh(user)
        project = Project(name="P", user_id=user.id)
        session.add(project)
        session.commit()
        session.refresh(project)

        entry = FileEntry(project_id=project.id, name="main.tex", type="file")
        session.add(entry)
        session.commit()
        session.refresh(entry)
        create_file_snapshot(session, entry.id, "Hello world")

        _nest_entry(session, project.id, "chapters", "intro.tex", "Chapter intro")
        _nest_entry(session, project.id, "appendix", "intro.tex", "Appendix intro")

        # An uploaded asset: `file_url` set and `size_bytes` populated, which is
        # the only entry kind where that column means anything.
        session.add(FileEntry(project_id=project.id, name="fig.png", type="file",
                              file_url="https://example.invalid/fig.png",
                              mime_type="image/png", size_bytes=1234))

        task = AgentTask(project_id=project.id, user_id=user.id, prompt="p",
                         mode="review", status=TASK_QUEUED, max_iterations=25,
                         max_compiles=20, max_tokens=2_000_000)
        session.add(task)
        session.commit()
        session.refresh(task)

        yield settings, engine, project.id, entry.id, task.id

    _engines.pop(url, None)
    engine.dispose()


def _ctx_for(engine, settings, task_id: int) -> ToolContext:
    with Session(engine) as session:
        task = session.get(AgentTask, task_id)
        return ToolContext(
            task_id=task.id,
            project_id=task.project_id,
            user_id=task.user_id,
            # A factory, not this session: it is closed by the time a tool runs.
            session_factory=lambda: Session(engine),
            settings=settings,
        )


@pytest.fixture()
def ctx(fixture) -> ToolContext:
    settings, engine, _, _, task_id = fixture
    return _ctx_for(engine, settings, task_id)


@pytest.fixture()
def other_ctx(fixture) -> ToolContext:
    """A second task on the SAME project, so overlay isolation can be asserted.

    Terminal, because the partial unique index allows one active task per
    project -- a second queued task passes on SQLite and fails on Postgres. A
    task on a *different* project would make the entry-keyed resolvers raise
    instead of falling through to the snapshot, which is not what isolation
    means here.
    """
    settings, engine, project_id, _, _ = fixture
    with Session(engine) as session:
        first = session.exec(select(AgentTask)).one()
        other = AgentTask(project_id=project_id, user_id=first.user_id,
                          prompt="other", mode="review", status=TASK_CANCELLED,
                          max_iterations=25, max_compiles=20,
                          max_tokens=2_000_000)
        session.add(other)
        session.commit()
        session.refresh(other)
        other_id = other.id
    return _ctx_for(engine, settings, other_id)
