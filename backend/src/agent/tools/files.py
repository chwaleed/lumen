"""Reading the project as the agent should see it."""
from __future__ import annotations

from dataclasses import dataclass

from sqlmodel import Session

from src.agent.models import AgentTask
from src.agent.overlay import entry_path, overlay_content, overlay_creates
from src.agent.tools.base import ToolContext, ToolError
from src.file_entries.models import FileEntry
from src.file_entries.service import list_project_files
from src.file_snapshots.service import get_latest_file_snapshot
from src.projects.models import Project


@dataclass(frozen=True)
class FileInfo:
    path: str
    size_bytes: int | None
    is_asset: bool
    staged_create: bool = False


def file_content(session: Session, task: AgentTask, entry: FileEntry) -> tuple[str, int]:
    """What the agent should see for `entry`, and the version it came from.

    Defined here rather than with read_file because list_files needs it too: a
    .tex entry's `size_bytes` column is null (it is set only for uploads), so the
    only honest size is the length of what a read would return.

    Version 0 means no snapshot yet. The overlay wins when it has an opinion,
    which is what stops the agent reading back its own edit and finding it gone.
    """
    staged = overlay_content(session, task.id, entry)
    snapshot = get_latest_file_snapshot(session, entry.id)
    version = 0 if snapshot is None else snapshot.version
    if staged is not None:
        return staged, version
    return ("" if snapshot is None else snapshot.content), version


def _list_files(session: Session, task: AgentTask) -> list[FileInfo]:
    """The project's file tree: paths and sizes, never content.

    Staged creates are included and flagged, because a tree that omits the file
    the agent just wrote invites it to write the file twice.
    """
    project = session.get(Project, task.project_id)
    if project is None:
        return []

    out: list[FileInfo] = []
    for entry in list_project_files(session, project):
        if entry.type == "folder":
            continue
        # `size_bytes` on FileEntry is set only for uploads
        # (file_entries/service.py:127), so every .tex would report None. Take
        # the length of what the agent would actually read, which is also the
        # number that tells it whether a read will clear the ceiling.
        if entry.file_url:
            size = entry.size_bytes
        else:
            size = len(file_content(session, task, entry)[0].encode("utf-8"))
        out.append(FileInfo(
            path=entry_path(session, entry),
            size_bytes=size,
            is_asset=bool(entry.file_url),
        ))

    existing = {info.path for info in out}
    for path, content in overlay_creates(session, task.id).items():
        if path not in existing:
            out.append(FileInfo(
                path=path,
                size_bytes=len(content.encode("utf-8")),
                is_asset=False,
                staged_create=True,
            ))

    return sorted(out, key=lambda i: i.path)


def list_files(ctx: ToolContext) -> list[FileInfo]:
    """The public tool. The wrapper owns the transaction; `_list_files` does the work.

    THE SHAPE THE OTHER EIGHT TOOLS COPY, AND ITS ONE RULE: the private half
    returns PLAIN DATA -- a dataclass, a scalar, a list of them -- never an ORM
    instance and never anything holding one. `expire_on_commit` defaults to True
    and the `with` block closes the session, so an ORM object handed back here
    is detached AND expired: the caller's first attribute read raises
    DetachedInstanceError. `list_files` returns frozen dataclasses and so hides
    this completely, but `stage_edit` returns an `AgentFileEdit` and
    `record_step` returns an `AgentStep` -- so a tool that stages must read what
    it needs off those rows BEFORE committing and return the values, not the
    rows. Fixed as a contract rather than with `expire_on_commit=False` because
    a detached object is the symptom; "tools return data" is the rule, and it is
    also what keeps a tool's result serialisable for the transcript.

    Nothing is staged here, so the commit is only for consistency of shape:
    "when does a tool commit" has to have one answer rather than nine. Most
    tools are read-only -- only `edit_file` and `write_file` stage, and
    `run_compile` deliberately uses several short transactions because it
    blocks -- so the empty commit buys uniformity, not a write.
    """
    with ctx.session() as session:
        task = session.get(AgentTask, ctx.task_id)
        if task is None:
            raise ToolError("This agent task no longer exists.")
        result = _list_files(session, task)
        session.commit()
        return result
