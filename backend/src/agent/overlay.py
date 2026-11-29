"""Reading and writing the overlay.

Staged edits live here and never in the project until someone accepts them,
which is what makes a run abortable at any point with nothing to clean up.
"""
from __future__ import annotations

from collections.abc import Callable

from sqlmodel import Session, select

from src.agent.models import EDIT_PENDING, OP_CREATE, OP_EDIT, AgentFileEdit
from src.agent.replacements import (
    Replacement,
    apply_replacement,
    from_dicts,
    to_dicts,
)
from src.core.config import Settings, get_settings
from src.file_entries.models import FileEntry
from src.file_snapshots.service import content_hash, get_latest_file_snapshot
from src.shared.project_files import is_executed_by_toolchain


class OverlayError(Exception):
    """A staged edit cannot be recorded."""


def _row(session: Session, task_id: int, path: str) -> AgentFileEdit | None:
    return session.exec(
        select(AgentFileEdit).where(
            AgentFileEdit.task_id == task_id, AgentFileEdit.path == path
        )
    ).first()


def overlay_rows(session: Session, task_id: int) -> list[AgentFileEdit]:
    return list(
        session.exec(
            select(AgentFileEdit)
            .where(AgentFileEdit.task_id == task_id)
            .order_by(AgentFileEdit.path)
        ).all()
    )


def overlay_content(session: Session, task_id: int, entry: FileEntry) -> str | None:
    """What this task should see for `entry`, or None to use the snapshot.

    Without this, the agent edits a file, reads it back, and sees its own change
    missing -- which looks like a silent failure rather than an error.
    """
    row = _row(session, task_id, entry.name)
    return None if row is None else row.preview_content


def overlay_resolver(session: Session, task_id: int) -> Callable[[FileEntry], str | None]:
    """The callable `materialise_project` takes, so a compile sees staged edits."""

    def resolve(entry: FileEntry) -> str | None:
        return overlay_content(session, task_id, entry)

    return resolve


def _check_size(content: str, settings: Settings) -> None:
    size = len(content.encode("utf-8"))
    if size > settings.agent_max_file_bytes:
        raise OverlayError(
            f"The result would be {size} bytes, over the "
            f"{settings.agent_max_file_bytes} byte ceiling for one file."
        )


def stage_edit(
    session: Session,
    task_id: int,
    entry: FileEntry,
    replacement: Replacement,
    settings: Settings | None = None,
) -> AgentFileEdit:
    """Append one replacement to this task's row for `entry`.

    Raises `NoMatch` or `Ambiguous` from the replacement engine, which is the
    point: the caller has to include enough context to be unambiguous, and the
    refusal is what the agent reads and reacts to.
    """
    settings = settings or get_settings()

    if entry.file_url:
        raise OverlayError(
            f"{entry.name!r} is an uploaded asset, not editable text."
        )
    if is_executed_by_toolchain(entry.name):
        raise OverlayError(
            f"{entry.name!r} is run by the LaTeX toolchain rather than typeset."
        )

    row = _row(session, task_id, entry.name)

    if row is None:
        snapshot = get_latest_file_snapshot(session, entry.id)
        base_content = "" if snapshot is None else snapshot.content
        # Apply before writing anything, so a refusal leaves no row behind.
        preview = apply_replacement(base_content, replacement)
        _check_size(preview, settings)
        row = AgentFileEdit(
            task_id=task_id,
            file_entry_id=entry.id,
            path=entry.name,
            op=OP_EDIT,
            edits=to_dicts([replacement]),
            preview_content=preview,
            base_snapshot_id=None if snapshot is None else snapshot.id,
            base_content_sha256=content_hash(base_content),
            status=EDIT_PENDING,
        )
        session.add(row)
        return row

    # The base stays what the agent first read. Moving it to the latest preview
    # would make accept re-apply against a target that keeps shifting.
    preview = apply_replacement(row.preview_content, replacement)
    _check_size(preview, settings)
    row.edits = to_dicts([*from_dicts(row.edits or []), replacement])
    row.preview_content = preview
    session.add(row)
    return row


def stage_create(
    session: Session,
    task_id: int,
    project_id: int,
    path: str,
    content: str,
    settings: Settings | None = None,
) -> AgentFileEdit:
    """Stage a new file.

    Refuses a path that already exists: that is an edit, and allowing it here
    would let a whole-document overwrite arrive looking like a create.
    """
    settings = settings or get_settings()

    if is_executed_by_toolchain(path):
        raise OverlayError(
            f"{path!r} is run by the LaTeX toolchain rather than typeset."
        )
    _check_size(content, settings)

    existing = session.exec(
        select(FileEntry).where(
            FileEntry.project_id == project_id, FileEntry.name == path
        )
    ).first()
    if existing is not None:
        raise OverlayError(f"{path!r} already exists; edit it instead of creating it.")

    if _row(session, task_id, path) is not None:
        raise OverlayError(f"{path!r} is already staged by this task.")

    row = AgentFileEdit(
        task_id=task_id,
        file_entry_id=None,
        path=path,
        op=OP_CREATE,
        edits=None,
        content=content,
        preview_content=content,
        base_snapshot_id=None,
        base_content_sha256=None,
        status=EDIT_PENDING,
    )
    session.add(row)
    return row
