"""Accept, reject and undo: the transaction boundaries.

Accept re-applies an overlay row's replacements to the file's *current* content
rather than comparing version numbers. A replacement that still matches at
exactly one position is unambiguous however the rest of the file moved, so a
human editing a different paragraph is not a conflict -- which is the single
behaviour that makes staged agent edits usable on a document someone else is
also working on. A match that has become ambiguous, or vanished, conflicts and
writes nothing.

A `replace_all` row is the exception, deliberately: it asserted "every
occurrence", so it has no uniqueness to lose and rewrites the matches the file
has when accept runs -- including any the human added during review.
"""
from __future__ import annotations

from sqlmodel import Session, select

from src.agent.models import (
    AgentFileEdit,
    AgentTask,
    EDIT_APPLIED,
    EDIT_CONFLICTED,
    EDIT_PENDING,
    EDIT_REJECTED,
    OP_CREATE,
    TASK_COMPLETED,
    TASK_REJECTED,
    TASK_TERMINAL_STATUSES,
)
from src.agent.replacements import ReplacementError, apply_replacements, from_dicts
from src.agent.schemas import AppliedFile
from src.core.config import Settings, get_settings
from src.core.security import utc_now
from src.file_entries.models import FileEntry
from src.file_snapshots.models import FileSnapshot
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
) -> int | None:
    """The id of folder `name` under `parent_id`, created if it is missing.

    An overlay row stores a project-relative path, but a FileEntry stores one
    name plus a parent. Flattening "chapters/new.tex" into the name would leave
    a separator in it, and `project_source_paths` refuses a name like that for
    the whole project -- so every later compile breaks, not just this file.

    None when a *non-folder* entry already holds the name, which the caller
    turns into a conflict. Minting the folder anyway left two entries with one
    name, `project_source_paths` then yielded both, and the next materialise
    raised NotADirectoryError on the write -- so every compile in the project
    failed until someone deleted one, long after this accept.
    """
    taken = session.exec(
        select(FileEntry).where(
            FileEntry.project_id == project_id,
            FileEntry.parent_id == parent_id,
            FileEntry.name == name,
            FileEntry.type != "folder",
        )
    ).first()
    if taken is not None:
        return None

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


def _settle(session: Session, task: AgentTask, status: str) -> None:
    """End the run once no row is still waiting on a decision.

    `awaiting_review` is one of TASK_ACTIVE_STATUSES and a partial unique index
    allows a project only one active task, so a run left in review holds the
    slot and the user cannot submit another. A row still pending means the
    review genuinely is not over -- accepting one file of three is not the end
    of the run -- so only an empty pending set settles it.
    """
    pending = session.exec(
        select(AgentFileEdit.id).where(
            AgentFileEdit.task_id == task.id,
            AgentFileEdit.status == EDIT_PENDING,
        )
    ).first()
    if pending is not None:
        return

    task.status = status
    task.finished_at = utc_now()
    session.add(task)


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

    # A decided run is not re-decidable. With no pending rows left, `_settle`'s
    # guard clause passes and it overwrote the terminal status, so accepting an
    # already-undone run reported `completed` with a fresh `finished_at` while
    # nothing it wrote was in the project. The guard belongs here rather than in
    # `_settle`, which `undo_task` calls deliberately to revise `completed` to
    # `rejected`.
    if task.status in TASK_TERMINAL_STATUSES:
        return []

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
                if parent_id is None:
                    break
            if folders and parent_id is None:
                conflict(
                    row,
                    f"{row.path!r} needs a folder named {folder!r}, but a file "
                    "of that name is already there.",
                )
                continue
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

    # Completed even when every row conflicted: the decision was made, and the
    # rows carry what came of it. What matters here is that the run stops
    # holding the project's one active-task slot.
    _settle(session, task, TASK_COMPLETED)

    # A concurrent save can plan the same version number this accept did; the
    # unique index stops the second one landing, and this turns that into a 409
    # the client can act on rather than an unexplained 500.
    commit_snapshot(session)
    return results


class UndoError(Exception):
    """An accepted run cannot be undone safely."""


def reject_task(
    session: Session,
    task: AgentTask,
    paths: list[str] | None = None,
) -> list[AppliedFile]:
    """Discard staged edits. The project is untouched, because it always was."""
    # The mirror of the guard in `accept_task`: the rows of an accepted run are
    # still EDIT_APPLIED and its text is still in the project, so calling the
    # run rejected would be a lie about the file.
    if task.status in TASK_TERMINAL_STATUSES:
        return []

    statement = select(AgentFileEdit).where(
        AgentFileEdit.task_id == task.id,
        AgentFileEdit.status == EDIT_PENDING,
    )
    if paths is not None:
        statement = statement.where(AgentFileEdit.path.in_(paths))

    results: list[AppliedFile] = []
    for row in session.exec(statement.order_by(AgentFileEdit.path)).all():
        row.status = EDIT_REJECTED
        session.add(row)
        results.append(AppliedFile(path=row.path, status=EDIT_REJECTED))

    _settle(session, task, TASK_REJECTED)
    session.commit()
    return results


def _applied_rows(session: Session, task: AgentTask) -> list[AgentFileEdit]:
    return list(
        session.exec(
            select(AgentFileEdit).where(
                AgentFileEdit.task_id == task.id,
                AgentFileEdit.status == EDIT_APPLIED,
            )
        ).all()
    )


def undo_available(session: Session, task: AgentTask) -> bool:
    """True while every snapshot this run wrote is still the latest for its file.

    Advisory only -- `undo_task` re-checks. This exists so the UI can hide a
    button that would fail.
    """
    recoverable = False
    for row in _applied_rows(session, task):
        # Nothing to restore for *this row*: the human deleted the file and ON
        # DELETE SET NULL cleared the id. `undo_task` skips it and restores the
        # rest, so it must not sink the run -- saying False here would hide a
        # button that works.
        if row.file_entry_id is None:
            continue

        # Restoring would destroy work done since. `undo_task` refuses the
        # whole run on this one, so the button genuinely would fail. Different
        # condition, different consequence: only this one is fatal.
        latest = get_latest_file_snapshot(session, row.file_entry_id)
        if latest is None or latest.id != row.applied_snapshot_id:
            return False
        recoverable = True

    # Not vacuously true: a run with nothing left to restore -- never accepted,
    # already undone, or every target deleted -- has nothing to offer.
    return recoverable


def undo_task(session: Session, task: AgentTask) -> list[AppliedFile]:
    """Revert an accepted run by writing new restoring snapshots.

    Nothing is deleted or mutated, so the history shows what actually happened
    and the undo is itself undoable (ADR 0007). A file the run *created* is the
    exception: no content preceded it, so its entry is removed.

    The availability check is repeated here, inside the write, because the
    version it was offered under can move while the user looks at the button.
    """
    rows = _applied_rows(session, task)

    for row in rows:
        if row.file_entry_id is None:
            continue
        latest = get_latest_file_snapshot(session, row.file_entry_id)
        if latest is None or latest.id != row.applied_snapshot_id:
            raise UndoError(
                f"{row.path!r} has changed since this run was accepted. "
                "Undoing now would discard that work; use version history instead."
            )

    results: list[AppliedFile] = []
    for row in rows:
        # Nothing to restore, in either branch: the human deleted the file
        # after accept and ON DELETE SET NULL cleared the ids. Skipping is not
        # cosmetic -- `file_snapshots.file_id` is NOT NULL, so restoring a null
        # one raised IntegrityError from the flush below, which is a 500 rather
        # than the intended 409, leaves the caller holding a session it does
        # not know to roll back, and takes every other row's restoration in
        # this run down with it.
        if row.file_entry_id is None:
            continue

        if row.op == OP_CREATE:
            entry = session.get(FileEntry, row.file_entry_id)
            if entry is not None:
                session.delete(entry)
            results.append(AppliedFile(path=row.path, status="undone"))
            row.status = EDIT_REJECTED
            session.add(row)
            continue

        # `with_for_update`, and a re-read rather than reusing the check loop's:
        # the check and the write are separate statements, so under READ
        # COMMITTED a human's save can commit between them, and
        # `create_file_snapshot` recomputes `version` from a fresh read -- so it
        # plans N+2, the unique (file_id, version) index never fires, and their
        # text survives only in history while the editor shows reverted
        # content. Comparing here NARROWS that window; it does not close it. A
        # plain reader never blocks on a row lock under MVCC, and every save
        # reads unlocked and then inserts, so FOR UPDATE here only serialises
        # two concurrent undos -- a save landing between this re-read and our
        # insert still wins. Closing it means locking `file_entries` on both
        # paths, allocating `version` in the database, or SERIALIZABLE plus
        # code to retry the serialization failures it raises -- none of them
        # local, each landing on `create_file_snapshot`, which every save in
        # the product routes through. SQLAlchemy omits FOR UPDATE on SQLite,
        # where a write transaction is exclusive anyway.
        latest = session.exec(
            select(FileSnapshot)
            .where(FileSnapshot.file_id == row.file_entry_id)
            .order_by(FileSnapshot.version.desc(), FileSnapshot.id.desc())
            .with_for_update()
        ).first()
        if latest is None or latest.id != row.applied_snapshot_id:
            raise UndoError(
                f"{row.path!r} has changed since this run was accepted. "
                "Undoing now would discard that work; use version history instead."
            )

        previous = session.exec(
            select(FileSnapshot)
            .where(
                FileSnapshot.file_id == row.file_entry_id,
                FileSnapshot.id != row.applied_snapshot_id,
            )
            .order_by(FileSnapshot.version.desc(), FileSnapshot.id.desc())
        ).first()
        restored = "" if previous is None else previous.content
        snapshot = create_file_snapshot(session, row.file_entry_id, restored)
        session.flush()
        results.append(AppliedFile(path=row.path, status="undone",
                                   snapshot_id=snapshot.id))

        # Rejected, not left applied: the row is the record of what is in the
        # project, and an undone row is not. It also makes a second undo a
        # clean no-op instead of a second "undone" for work already reverted --
        # which the staleness check cannot catch on a create row, whose ids are
        # both null once its entry is gone.
        row.status = EDIT_REJECTED
        session.add(row)

    # Rejected, not completed: nothing this run wrote is in the project any
    # more, and a later reader of the history should not be told otherwise.
    if results:
        _settle(session, task, TASK_REJECTED)

    # Not session.commit(): two savers can plan the same version number, and
    # the unique index on (file_id, version) is what stops the second landing.
    # This turns that rejection into a 409 the client can act on.
    commit_snapshot(session)
    return results
