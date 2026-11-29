import hashlib

from fastapi import status
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from src.file_snapshots.models import FileSnapshot
from src.file_snapshots.schemas import MonacoContentChange
from src.shared.project_access import projects_exception

# One message for both ways a save can lose a race, because a client cannot act
# on the difference: either the version it based its edit on had already moved,
# or it had not when we checked and did by the time we wrote. The fix is the
# same -- re-read and send again.
VERSION_CONFLICT_MESSAGE = "Snapshot version conflict. Refresh and try again."


def commit_snapshot(session: Session) -> None:
    """Commit a pending snapshot, turning a lost version race into a 409.

    `create_file_snapshot` computes `version` from a read, so two savers can
    both plan the same number. The unique index on (file_id, version) is what
    stops the second one landing; without this, that rejection would surface to
    the user as an unexplained 500.
    """
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise projects_exception(VERSION_CONFLICT_MESSAGE, status.HTTP_409_CONFLICT) from None


def get_latest_file_snapshot(session: Session, file_id: int) -> FileSnapshot | None:
    return session.exec(
        select(FileSnapshot)
        .where(FileSnapshot.file_id == file_id)
        .order_by(FileSnapshot.version.desc(), FileSnapshot.id.desc())
    ).first()


def content_hash(content: str) -> str:
    """sha256 of a snapshot's content, hex.

    One definition, because a hash computed two slightly different ways is worse
    than no hash: the agent's conflict policy compares a recorded hash against a
    freshly computed one, and a mismatch there has to mean the content moved.
    """
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def create_file_snapshot(session: Session, file_id: int, content: str) -> FileSnapshot:
    latest_snapshot = get_latest_file_snapshot(session, file_id)
    next_version = 1 if latest_snapshot is None else latest_snapshot.version + 1

    snapshot = FileSnapshot(
        file_id=file_id,
        content=content,
        content_hash=content_hash(content),
        version=next_version,
    )
    session.add(snapshot)
    return snapshot


def apply_monaco_change(content: str, change: MonacoContentChange) -> str:
    start_index = change.range_offset
    end_index = change.range_offset + change.range_length

    if start_index < 0 or end_index < start_index or end_index > len(content):
        raise projects_exception("Invalid editor change range.", status.HTTP_400_BAD_REQUEST)

    return f"{content[:start_index]}{change.text}{content[end_index:]}"


def apply_monaco_changes(content: str, changes: list[MonacoContentChange]) -> str:
    next_content = content

    for change in changes:
        next_content = apply_monaco_change(next_content, change)

    return next_content


def create_file_snapshot_from_monaco_changes(
    session: Session,
    file_id: int,
    changes: list[MonacoContentChange],
    *,
    base_version: int | None = None,
) -> FileSnapshot:
    if not changes:
        raise projects_exception("At least one editor change is required.", status.HTTP_400_BAD_REQUEST)

    latest_snapshot = get_latest_file_snapshot(session, file_id)
    latest_content = "" if latest_snapshot is None else latest_snapshot.content
    latest_version = 0 if latest_snapshot is None else latest_snapshot.version

    if base_version is not None and base_version != latest_version:
        raise projects_exception(VERSION_CONFLICT_MESSAGE, status.HTTP_409_CONFLICT)

    updated_content = apply_monaco_changes(latest_content, changes)
    return create_file_snapshot(session, file_id, updated_content)


def list_file_snapshots(session: Session, file_id: int) -> list[FileSnapshot]:
    statement = (
        select(FileSnapshot)
        .where(FileSnapshot.file_id == file_id)
        .order_by(FileSnapshot.version.desc(), FileSnapshot.id.desc())
    )
    return list(session.exec(statement).all())
