from pathlib import Path

import pytest
from fastapi import HTTPException, status
from sqlmodel import Session, SQLModel, select

from src.auth.models import User
from src.core.config import Settings
from src.db.session import _engines, get_engine
from src.file_entries import models as _file_entry_models  # noqa: F401
from src.file_snapshots import models as _file_snapshot_models  # noqa: F401
from src.file_snapshots.schemas import MonacoContentChange
from src.file_snapshots.models import FileSnapshot
from src.file_snapshots.service import (
    VERSION_CONFLICT_MESSAGE,
    commit_snapshot,
    create_file_snapshot,
    create_file_snapshot_from_monaco_changes,
)
from src.projects.models import Project


@pytest.fixture()
def snapshot_engine(tmp_path: Path):
    db_path = tmp_path / "file-snapshots.db"
    database_url = f"sqlite:///{db_path.as_posix()}"
    settings = Settings(database_url=database_url)

    _engines.pop(database_url, None)
    engine = get_engine(settings)
    SQLModel.metadata.create_all(engine)

    try:
        yield engine
    finally:
        engine.dispose()
        _engines.pop(database_url, None)


def test_create_file_snapshot_from_monaco_changes_uses_latest_snapshot_content(snapshot_engine) -> None:
    from src.file_entries.models import FileEntry

    with Session(snapshot_engine) as session:
        user = User(
            email="snapshots@example.com",
            password_hash="hash",
            name="Snapshot User",
            is_active=True,
        )
        session.add(user)
        session.commit()
        session.refresh(user)

        project = Project(name="Snapshot Project", user_id=user.id)
        session.add(project)
        session.commit()
        session.refresh(project)

        file_entry = FileEntry(
            project_id=project.id,
            parent_id=None,
            name="main.tex",
            type="file",
            mime_type="text/x-tex",
            file_url=None,
        )
        session.add(file_entry)
        session.commit()
        session.refresh(file_entry)

        initial_snapshot = create_file_snapshot(session, file_entry.id, "Hello world")
        session.commit()
        session.refresh(initial_snapshot)

        updated_snapshot = create_file_snapshot_from_monaco_changes(
            session,
            file_entry.id,
            [
                MonacoContentChange(range_offset=6, range_length=5, text="Lumen"),
                MonacoContentChange(range_offset=11, range_length=0, text="!"),
            ],
            base_version=initial_snapshot.version,
        )
        session.commit()
        session.refresh(updated_snapshot)

        assert updated_snapshot.version == initial_snapshot.version + 1
        assert updated_snapshot.content == "Hello Lumen!"


def _seed_file(session: Session) -> int:
    from src.file_entries.models import FileEntry

    user = User(
        email="race@example.com", password_hash="hash", name="Racer", is_active=True
    )
    session.add(user)
    session.commit()
    session.refresh(user)

    project = Project(name="Race Project", user_id=user.id)
    session.add(project)
    session.commit()
    session.refresh(project)

    file_entry = FileEntry(project_id=project.id, parent_id=None, name="main.tex", type="file")
    session.add(file_entry)
    session.commit()
    session.refresh(file_entry)
    return file_entry.id


class TestConcurrentSaves:
    """Two savers reading `latest` before either commits plan the same version.

    Before the unique index both landed, and because `get_latest_file_snapshot`
    orders by version then id, the loser's content stayed on disk but was never
    read again -- a silent lost update. Now the second one is rejected, and
    `commit_snapshot` turns that rejection into the same 409 a stale
    `base_version` already returns, rather than an unexplained 500.
    """

    def test_the_loser_is_rejected_rather_than_shadowing_the_winner(
        self, snapshot_engine
    ) -> None:
        with Session(snapshot_engine) as setup:
            file_id = _seed_file(setup)
            create_file_snapshot(setup, file_id, "v1")
            setup.commit()

        first, second = Session(snapshot_engine), Session(snapshot_engine)
        try:
            create_file_snapshot(first, file_id, "from A")
            create_file_snapshot(second, file_id, "from B")  # also plans version 2
            commit_snapshot(first)

            with pytest.raises(HTTPException) as excinfo:
                commit_snapshot(second)

            assert excinfo.value.status_code == status.HTTP_409_CONFLICT
            assert excinfo.value.detail == VERSION_CONFLICT_MESSAGE
        finally:
            first.close()
            second.close()

        with Session(snapshot_engine) as check:
            rows = check.exec(
                select(FileSnapshot)
                .where(FileSnapshot.file_id == file_id)
                .order_by(FileSnapshot.version)
            ).all()
            assert [(row.version, row.content) for row in rows] == [(1, "v1"), (2, "from A")]

    def test_a_later_save_still_succeeds_after_a_rejection(self, snapshot_engine) -> None:
        # The rollback must leave the session usable, or one lost race would
        # wedge the file for the rest of the request.
        with Session(snapshot_engine) as setup:
            file_id = _seed_file(setup)
            create_file_snapshot(setup, file_id, "v1")
            setup.commit()

        with Session(snapshot_engine) as winner:
            create_file_snapshot(winner, file_id, "winner")
            commit_snapshot(winner)

        with Session(snapshot_engine) as loser:
            loser.add(FileSnapshot(file_id=file_id, content="dupe", version=2))
            with pytest.raises(HTTPException):
                commit_snapshot(loser)

            create_file_snapshot(loser, file_id, "retried")
            commit_snapshot(loser)

        with Session(snapshot_engine) as check:
            rows = check.exec(
                select(FileSnapshot)
                .where(FileSnapshot.file_id == file_id)
                .order_by(FileSnapshot.version)
            ).all()
            assert [(row.version, row.content) for row in rows] == [
                (1, "v1"),
                (2, "winner"),
                (3, "retried"),
            ]
