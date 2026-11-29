"""Staged edits, and the read-through that makes them visible to their own task.

Without the read-through the agent edits a file, reads it back, and sees its own
change missing -- which is worse than an error, because it looks like the edit
silently failed.
"""
from pathlib import Path

import pytest
from sqlmodel import Session

from src.agent.models import EDIT_PENDING, OP_CREATE, OP_EDIT
from src.agent.overlay import (
    OverlayError,
    overlay_content,
    overlay_resolver,
    overlay_rows,
    stage_create,
    stage_edit,
)
from src.agent.replacements import Ambiguous, NoMatch, Replacement
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.service import content_hash, create_file_snapshot


@pytest.fixture()
def fixture(tmp_path: Path):
    """A project with main.tex at 'Hello world', and a queued task."""
    from src.agent.models import AgentTask
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    url = f"sqlite:///{(tmp_path / 'overlay.db').as_posix()}"
    settings = Settings(database_url=url)
    init_db(settings)
    engine = get_engine(settings)

    with Session(engine) as session:
        user = User(name="O", email="ov@example.com",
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
        task = AgentTask(project_id=project.id, user_id=user.id, prompt="p",
                         mode="review", max_iterations=25, max_compiles=20,
                         max_tokens=2_000_000)
        session.add(task)
        session.commit()
        session.refresh(task)
        yield settings, engine, project.id, entry.id, task.id

    _engines.pop(url, None)
    engine.dispose()


class TestStageEdit:
    def test_creates_a_row_and_records_the_base(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            row = stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()

            assert row.op == OP_EDIT
            assert row.status == EDIT_PENDING
            assert row.preview_content == "Goodbye world"
            # The base is what accept re-applies against.
            assert row.base_content_sha256 == content_hash("Hello world")
            assert row.base_snapshot_id is not None

    def test_a_second_edit_appends_and_composes(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            row = stage_edit(session, task_id, entry, Replacement("world", "everyone"))
            session.commit()

            assert len(row.edits) == 2
            assert row.preview_content == "Goodbye everyone"
            # Still one row for the path.
            assert len(overlay_rows(session, task_id)) == 1

    def test_a_second_edit_keeps_the_original_base(self, fixture) -> None:
        # The base is the content the agent first read, not the latest preview,
        # or accept would re-apply against a moving target.
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            first = stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            base = first.base_content_sha256
            second = stage_edit(session, task_id, entry, Replacement("world", "everyone"))
            session.commit()

            assert second.base_content_sha256 == base

    def test_a_replacement_that_does_not_match_the_preview_is_refused(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            with pytest.raises(NoMatch):
                stage_edit(session, task_id, entry, Replacement("absent", "x"))
            session.rollback()

            # Nothing left behind.
            assert overlay_rows(session, task_id) == []

    def test_an_ambiguous_replacement_is_refused(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            create_file_snapshot(session, entry_id, "a b a")
            session.commit()
            with pytest.raises(Ambiguous):
                stage_edit(session, task_id, entry, Replacement("a", "c"))

    def test_content_over_the_ceiling_is_refused(self, fixture) -> None:
        settings, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            huge = "x" * (settings.agent_max_file_bytes + 1)
            with pytest.raises(OverlayError):
                stage_edit(session, task_id, entry, Replacement("Hello world", huge))


class TestStageCreate:
    def test_creates_a_row_with_no_base(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            row = stage_create(session, task_id, project_id, "appendix.tex", "New file.")
            session.commit()

            assert row.op == OP_CREATE
            assert row.preview_content == "New file."
            # Nothing preceded it, so there is nothing to restore to on undo.
            assert row.base_snapshot_id is None
            assert row.base_content_sha256 is None
            assert row.file_entry_id is None

    def test_refuses_a_path_that_already_exists(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            with pytest.raises(OverlayError):
                stage_create(session, task_id, project_id, "main.tex", "clobber")


class TestReadThrough:
    def test_returns_the_overlay_when_one_exists(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()

            assert overlay_content(session, task_id, entry) == "Goodbye world"

    def test_returns_none_when_the_task_has_not_touched_the_file(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            assert overlay_content(session, task_id, entry) is None

    def test_one_task_cannot_see_another_task_overlay(self, fixture) -> None:
        """A finished run's overlay must not leak into the next run.

        The two tasks cannot both be active: the partial unique index of §3.1
        allows one active task per project, so the realistic shape is a
        completed run followed by a new one. An earlier draft of this test gave
        both tasks the default `queued` status, which passed on SQLite only
        because the partial index is Postgres-only -- and would have failed the
        moment it ran against Postgres.
        """
        from src.agent.models import TASK_COMPLETED, AgentTask

        _, engine, project_id, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            first = session.get(AgentTask, task_id)
            first.status = TASK_COMPLETED
            session.add(first)

            other = AgentTask(project_id=project_id, user_id=first.user_id,
                              prompt="p", mode="review", max_iterations=1,
                              max_compiles=1, max_tokens=1000)
            session.add(other)
            session.commit()
            session.refresh(other)

            assert overlay_content(session, other.id, entry) is None

    def test_the_resolver_matches_the_read_through(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()

            resolve = overlay_resolver(session, task_id)
            assert resolve(entry) == "Goodbye world"
