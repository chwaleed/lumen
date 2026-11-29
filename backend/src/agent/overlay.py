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
from src.projects.models import Project
from src.shared.project_files import (
    MAX_DEPTH,
    ProjectFilesError,
    is_executed_by_toolchain,
    project_source_paths,
    safe_component,
)


class OverlayError(Exception):
    """A staged edit cannot be recorded."""


def _row(session: Session, task_id: int, path: str) -> AgentFileEdit | None:
    return session.exec(
        select(AgentFileEdit).where(
            AgentFileEdit.task_id == task_id, AgentFileEdit.path == path
        )
    ).first()


def overlay_rows(session: Session, task_id: int) -> list[AgentFileEdit]:
    """Every row of this task's overlay, whatever its status.

    Deliberately unfiltered, unlike the read-through: this is what a review
    panel lists, and a run's conflicted and applied rows are most of what the
    reviewer needs to see. Filtering here would hide exactly the outcomes
    someone opens the panel to read.
    """
    return list(
        session.exec(
            select(AgentFileEdit)
            .where(AgentFileEdit.task_id == task_id)
            .order_by(AgentFileEdit.path)
        ).all()
    )


def overlay_creates(session: Session, task_id: int) -> dict[str, str]:
    """This task's staged new files, as project-relative path -> content.

    A create has no `FileEntry`, so `project_source_paths` never yields it and
    the entry-keyed resolver can never be asked about it. Without this a staged
    create was invisible to a compile: latexmk reported the \\input target
    missing and the agent set about fixing a problem that did not exist.

    Pending only, for the same reason the read-through is: an accepted create is
    a real project file by now, and a rejected one was never written.
    """
    rows = session.exec(
        select(AgentFileEdit).where(
            AgentFileEdit.task_id == task_id,
            AgentFileEdit.op == OP_CREATE,
            AgentFileEdit.status == EDIT_PENDING,
        )
    ).all()
    # `content`, not `preview_content`, because that is what accept writes.
    return {row.path: row.content or "" for row in rows}


def entry_path(session: Session, entry: FileEntry) -> str:
    """The project-relative path of `entry`, e.g. 'chapters/intro.tex'.

    Must agree with what `project_source_paths` yields for the same entry: the
    compile resolver matches staged content to files by this string, so if the two
    disagree the overlay writes one file's edit into another. `session.get` reads
    the identity map, so walking a parent chain twice in one session is not two
    round trips.
    """
    parts = [entry.name]
    parent_id = entry.parent_id
    # `project_source_paths` walks top-down from the roots, so a parent cycle is
    # unreachable there -- a cycle has no root, so its nodes are never visited.
    # This walk goes bottom-up and would spin forever on one, which in the agent
    # worker is a pegged CPU rather than an error. Bounded by the same constant so
    # that past the limit both functions refuse instead of disagreeing.
    for _ in range(MAX_DEPTH + 1):
        if parent_id is None:
            return "/".join(reversed(parts))
        parent = session.get(FileEntry, parent_id)
        if parent is None:
            break
        parts.append(parent.name)
        parent_id = parent.parent_id
    else:
        raise OverlayError("Project tree is nested too deeply.")
    return "/".join(reversed(parts))


def overlay_content(session: Session, task_id: int, entry: FileEntry) -> str | None:
    """What this task should see for `entry`, or None to use the snapshot.

    Without this, the agent edits a file, reads it back, and sees its own change
    missing -- which looks like a silent failure rather than an error.
    """
    row = _row(session, task_id, entry_path(session, entry))
    # Pending only, because the overlay means "staged and still undecided". The
    # filter is here and not in `_row`, which is the unique-index lookup the two
    # write paths need unscoped by status: that index covers every status, so a
    # `stage_create` that could not see a settled row would pass its duplicate
    # check and then fail on the insert instead.
    #
    # An applied row is the case that was a plain wrong answer rather than a
    # latent one. When accept re-applies to moved content, what it wrote is
    # deliberately not the preview -- that is what `differs_from_preview`
    # reports -- so serving the preview shadowed the snapshot accept had just
    # written and rendered the human's edit missing. Conflicted and rejected
    # rows describe edits that were refused or discarded; nothing wrote them.
    if row is None or row.status != EDIT_PENDING:
        return None

    # Edits only. One channel per op: edits come through here keyed on an entry,
    # creates through `overlay_creates`. Being asked about a create by entry
    # means the file exists for real -- the human added it while the run waited
    # -- so the row is one accept will certainly conflict, and answering with
    # its content would hide the human's new file behind text that is never
    # going to be applied.
    if row.op != OP_EDIT:
        return None
    return row.preview_content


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

    path = entry_path(session, entry)
    row = _row(session, task_id, path)

    if row is None:
        snapshot = get_latest_file_snapshot(session, entry.id)
        base_content = "" if snapshot is None else snapshot.content
        # Apply before writing anything, so a refusal leaves no row behind.
        preview = apply_replacement(base_content, replacement)
        _check_size(preview, settings)
        row = AgentFileEdit(
            task_id=task_id,
            file_entry_id=entry.id,
            path=path,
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


def stage_edit_on_create(
    session: Session,
    task_id: int,
    path: str,
    replacement: Replacement,
    settings: Settings | None = None,
) -> AgentFileEdit:
    """Fold one replacement into this task's pending create at `path`.

    The create channel's half of `stage_edit`, and it has to exist separately
    because a create has NO `FileEntry` -- `stage_edit` is keyed on one, so it
    can never be asked about a create. Nor can the edit become its own row:
    `uq_agent_file_edits_task_path` covers (task_id, path), so the only correct
    answer is to rewrite the row already there.

    The new text goes into `content` and `edits` stays None. A create carries
    the whole file and accept writes `content` verbatim, so there is no base
    snapshot for a replacement list to replay against -- recording the
    replacements would describe an apply step that never runs.
    """
    settings = settings or get_settings()

    row = _row(session, task_id, path)
    if row is None or row.op != OP_CREATE or row.status != EDIT_PENDING:
        raise OverlayError(f"{path!r} is not a file this task staged as new.")

    # Apply before writing anything, so a NoMatch or Ambiguous leaves the
    # staged create exactly as the agent last saw it.
    content = apply_replacement(row.content or "", replacement)
    _check_size(content, settings)
    row.content = content
    # Both, and they must not drift: `content` is what accept writes and
    # `preview_content` is what the review panel shows. For a create they are
    # the same document.
    row.preview_content = content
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

    # `path` arrives from the model, so it is validated here rather than at
    # materialise time: safe_component rejects traversal and separators per
    # segment, and rejects the toolchain-executed names on any segment.
    if not path or path.startswith("/") or path.endswith("/"):
        raise OverlayError(f"{path!r} is not a project-relative file path.")
    try:
        for segment in path.split("/"):
            safe_component(segment)
    except ProjectFilesError as exc:
        raise OverlayError(str(exc)) from exc
    _check_size(content, settings)

    # Compare against real project-relative paths. `FileEntry.name == path` would
    # match a basename living in any folder, so a legitimate root-level create got
    # refused because an unrelated chapters/appendix.tex existed, and a nested
    # create was never refused at all.
    project = session.get(Project, project_id)
    if project is None:
        raise OverlayError("The project this edit targets no longer exists.")
    if path in {rel_path for _, rel_path in project_source_paths(session, project)}:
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
