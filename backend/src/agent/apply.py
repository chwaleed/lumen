"""Accept, reject and undo: the transaction boundaries.

Accept re-applies an overlay row's replacements to the file's *current* content
rather than comparing version numbers. A replacement that still matches uniquely
is unambiguous however the rest of the file moved, so a human editing a
different paragraph is not a conflict -- which is the single behaviour that
makes staged agent edits usable on a document someone else is also working on.
"""
from __future__ import annotations

from sqlmodel import Session, select

from src.agent.models import (
    AgentFileEdit,
    AgentTask,
    EDIT_APPLIED,
    EDIT_CONFLICTED,
    EDIT_PENDING,
    OP_CREATE,
)
from src.agent.replacements import ReplacementError, apply_replacements, from_dicts
from src.agent.schemas import AppliedFile
from src.core.config import Settings, get_settings
from src.core.security import utc_now
from src.file_entries.models import FileEntry
from src.file_snapshots.service import (
    commit_snapshot,
    content_hash,
    create_file_snapshot,
    get_latest_file_snapshot,
)
from src.shared.project_files import project_source_paths


def _source_paths(session: Session, project_id: int) -> list[tuple[FileEntry, str]]:
    from src.projects.models import Project

    project = session.get(Project, project_id)
    return [] if project is None else project_source_paths(session, project)


def _project_bytes(session: Session, project_id: int) -> int:
    total = 0
    for entry, _ in _source_paths(session, project_id):
        # `size_bytes` only for uploaded assets, which have no snapshot and so
        # nothing else to measure. A text entry's `size_bytes` is
        # client-supplied and the accept loop always credits back the latest
        # snapshot, so taking it here would make the baseline and the
        # subtraction two different quantities -- and the error compounds,
        # because `projected` carries forward across rows.
        if entry.file_url:
            total += entry.size_bytes or 0
            continue
        snapshot = get_latest_file_snapshot(session, entry.id)
        if snapshot is not None:
            total += len(snapshot.content.encode("utf-8"))
    return total


def _resolve(session: Session, row: AgentFileEdit) -> tuple[str, bool]:
    """The content to write, and whether it differs from what was reviewed.

    Raises ReplacementError when the file moved in a way that makes the staged
    edit ambiguous or impossible -- which is a conflict, not a failure.
    """
    if row.op == OP_CREATE:
        return row.content or "", False

    # `file_entry_id` is ON DELETE SET NULL, so a null one on an edit row means
    # the human deleted the file mid-run. That is a conflict, never a create.
    entry = session.get(FileEntry, row.file_entry_id) if row.file_entry_id else None
    if entry is None:
        raise ReplacementError("The file this edit targets no longer exists.")

    snapshot = get_latest_file_snapshot(session, entry.id)
    current = "" if snapshot is None else snapshot.content

    if row.base_content_sha256 == content_hash(current):
        # Nothing moved: the preview is exactly what gets written.
        return row.preview_content, False

    # Something moved. Re-apply; a unique match is still unambiguous.
    applied = apply_replacements(current, from_dicts(row.edits or []))
    return applied, applied != row.preview_content


def _folder_id(
    session: Session, project_id: int, parent_id: int | None, name: str
) -> int:
    """The id of folder `name` under `parent_id`, created if it is missing.

    An overlay row stores a project-relative path, but a FileEntry stores one
    name plus a parent. Flattening "chapters/new.tex" into the name would leave
    a separator in it, and `project_source_paths` refuses a name like that for
    the whole project -- so every later compile breaks, not just this file.
    """
    folder = session.exec(
        select(FileEntry).where(
            FileEntry.project_id == project_id,
            FileEntry.parent_id == parent_id,
            FileEntry.name == name,
            FileEntry.type == "folder",
        )
    ).first()
    if folder is None:
        folder = FileEntry(
            project_id=project_id, parent_id=parent_id, name=name, type="folder"
        )
        session.add(folder)
        session.flush()
    return folder.id


def accept_task(
    session: Session,
    task: AgentTask,
    paths: list[str] | None = None,
    settings: Settings | None = None,
) -> list[AppliedFile]:
    """Apply the named overlay rows, or every pending one.

    Per file, so one conflict does not force discarding a whole reviewed run --
    which was the most expensive recovery path in the earlier design. Within the
    chosen subset it is one transaction, so partial application is unreachable.
    """
    settings = settings or get_settings()

    statement = select(AgentFileEdit).where(
        AgentFileEdit.task_id == task.id,
        AgentFileEdit.status == EDIT_PENDING,
    )
    if paths is not None:
        statement = statement.where(AgentFileEdit.path.in_(paths))
    rows = list(session.exec(statement.order_by(AgentFileEdit.path)).all())

    results: list[AppliedFile] = []
    projected = _project_bytes(session, task.project_id)

    def conflict(row: AgentFileEdit, reason: str) -> None:
        row.status = EDIT_CONFLICTED
        session.add(row)
        results.append(
            AppliedFile(path=row.path, status=EDIT_CONFLICTED, reason=reason)
        )

    for row in rows:
        try:
            content, differs = _resolve(session, row)
        except ReplacementError as exc:
            conflict(row, str(exc))
            continue

        # Re-check a create against the project: `stage_create` refused a path
        # that already existed, but the human can add that file while the run is
        # waiting for review, and two entries sharing one path make the
        # materialiser write whichever it reaches last.
        if row.op == OP_CREATE and row.path in {
            rel_path for _, rel_path in _source_paths(session, task.project_id)
        }:
            conflict(row, f"{row.path!r} now exists; it was created while you reviewed.")
            continue

        # Branch on `op`, not on a null entry: an edit row whose target is gone
        # has already conflicted above, and must never become a new file.
        entry = (
            None
            if row.op == OP_CREATE
            else session.get(FileEntry, row.file_entry_id)
        )

        # Charge the delta, so accepting several rows cannot creep past the
        # ceiling one row at a time.
        existing_bytes = 0
        if entry is not None:
            snapshot = get_latest_file_snapshot(session, entry.id)
            if snapshot is not None:
                existing_bytes = len(snapshot.content.encode("utf-8"))
        projected_after = projected - existing_bytes + len(content.encode("utf-8"))

        if projected_after > settings.project_max_bytes:
            conflict(
                row,
                f"Applying this would take the project to {projected_after} "
                f"bytes, over the {settings.project_max_bytes} byte ceiling.",
            )
            continue

        if entry is None:
            *folders, name = row.path.split("/")
            parent_id = None
            for folder in folders:
                parent_id = _folder_id(session, task.project_id, parent_id, folder)
            entry = FileEntry(
                project_id=task.project_id, parent_id=parent_id, name=name,
                type="file",
                mime_type="text/x-tex" if name.endswith(".tex") else "text/plain",
            )
            session.add(entry)
            session.flush()
            row.file_entry_id = entry.id

        snapshot = create_file_snapshot(session, entry.id, content)
        session.flush()

        row.status = EDIT_APPLIED
        row.applied_snapshot_id = snapshot.id
        row.applied_at = utc_now()
        session.add(row)
        projected = projected_after

        results.append(AppliedFile(
            path=row.path, status=EDIT_APPLIED, snapshot_id=snapshot.id,
            differs_from_preview=differs,
        ))

    # A concurrent save can plan the same version number this accept did; the
    # unique index stops the second one landing, and this turns that into a 409
    # the client can act on rather than an unexplained 500.
    commit_snapshot(session)
    return results
