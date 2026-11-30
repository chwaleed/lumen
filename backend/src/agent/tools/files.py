"""Reading the project as the agent should see it."""
from __future__ import annotations

from dataclasses import dataclass

from sqlmodel import Session

from src.agent.models import AgentTask
from src.agent.overlay import entry_path, overlay_content, overlay_creates
from src.agent.tools.base import (
    ToolContext,
    ToolError,
    args_hash,
    record_step,
    result_bytes,
    result_hash,
)
from src.core.config import Settings
from src.file_entries.models import FileEntry
from src.file_entries.service import list_project_files
from src.file_snapshots.service import content_hash, get_latest_file_snapshot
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
        # Recorded in the WRAPPER, unlike every other tool, because `outline`
        # and `search` both call `_list_files` to enumerate the tree: a step
        # row down there would put a phantom `list_files` call in the
        # transcript for each of them, and the repeat detector would see a
        # tool the agent never asked for.
        record_step(
            session, task, node="tool", iteration=ctx.iteration,
            tool_name="list_files", tool_input={},
            tool_output={"files": len(result), "result_bytes": result_bytes(result)},
            tool_args_sha256=args_hash({}),
            result_sha256=result_hash(result),
        )
        session.commit()
        return result


@dataclass(frozen=True)
class FileRead:
    path: str
    content: str
    start_line: int
    end_line: int
    total_lines: int
    version: int
    content_sha256: str


def resolve_entry(session: Session, task: AgentTask, path: str) -> FileEntry:
    """The entry at `path`, or a ToolError naming it.

    One lookup for every path-taking tool, so "what counts as a path" cannot
    drift between read_file, edit_file and search.
    """
    project = session.get(Project, task.project_id)
    if project is not None:
        for entry in list_project_files(session, project):
            if entry.type != "folder" and entry_path(session, entry) == path:
                return entry
    raise ToolError(f"No file at {path!r} in this project.")


def staged_create_content(session: Session, task: AgentTask, path: str) -> str | None:
    """This task's staged create at `path`, or None if there is not one.

    The path-keyed companion to `resolve_entry`, and deliberately a SIBLING
    rather than folded into it: a staged create has no `FileEntry` at all --
    that is the whole reason the create channel exists -- so `resolve_entry`
    could only serve one by returning a union that each of its callers then has
    to branch on. One accessor beside it, consulted first by the two tools that
    take a path to content, is two lines in each.

    It has to be consulted first, because `list_files`, `outline` and `search`
    all already show staged creates. Without it the agent was shown the file it
    had just written, then told by `read_file` and `edit_file` that no such file
    existed, and refused a second `write_file` as a duplicate -- a dead end
    mid-run with no way out.
    """
    return overlay_creates(session, task.id).get(path)


def _read_file(
    session: Session,
    task: AgentTask,
    path: str,
    offset: int | None = None,
    limit: int | None = None,
    *,
    iteration: int = 0,
    settings: Settings,
) -> FileRead:
    """Read `path` as this task sees it. `offset`/`limit` are 1-based lines.

    1-based because every other position the agent is shown is -- outline lines,
    search line numbers, locate line ranges, LaTeX error positions -- so a byte
    offset would be the only 0-based quantity in the tool surface.

    A whole-file read over the ceiling is refused rather than truncated: a
    silent truncation makes the agent reason about a document whose end it
    cannot see, and a thesis chapter is exactly that file.

    `settings` is required and there is no `get_settings()` fallback. The
    wrapper always passes one, so a fallback was unreachable through the tool --
    but live for Phase 3 or a test calling this half directly, and a tool
    reaching for configuration behind its caller's back is the one thing
    carrying `settings` on the context exists to prevent.
    """
    staged_create = staged_create_content(session, task, path)
    if staged_create is not None:
        # Version 0, which is what `file_content` already means by it: no
        # snapshot exists, because the file is not in the project yet.
        content, version = staged_create, 0
    else:
        entry = resolve_entry(session, task, path)
        if entry.file_url:
            raise ToolError(f"{path!r} is an uploaded asset, not editable text.")
        content, version = file_content(session, task, entry)
    whole_hash = content_hash(content)
    lines = content.split("\n")

    if offset is None and limit is None:
        size = len(content.encode("utf-8"))
        if size > settings.agent_max_read_bytes:
            raise ToolError(
                f"{path!r} is {size} bytes, over the "
                f"{settings.agent_max_read_bytes} byte ceiling for one read. "
                f"It has {len(lines)} lines; read it in pages with offset and limit."
            )
        start, end = 1, len(lines)
        slice_text = content
    else:
        start = max(1, offset or 1)
        end = len(lines) if limit is None else min(len(lines), start + limit - 1)
        slice_text = "\n".join(lines[start - 1:end])
        size = len(slice_text.encode("utf-8"))
        if size > settings.agent_max_read_bytes:
            raise ToolError(
                f"Lines {start}-{end} of {path!r} are {size} bytes, over the "
                f"{settings.agent_max_read_bytes} byte ceiling. Ask for fewer lines."
            )

    read = FileRead(path=path, content=slice_text, start_line=start, end_line=end,
                    total_lines=len(lines), version=version, content_sha256=whole_hash)
    args = {"path": path, "offset": offset, "limit": limit}
    record_step(
        session, task, node="tool", iteration=iteration, tool_name="read_file",
        tool_input=args,
        tool_args_sha256=args_hash(args),
        # Over the WHOLE result, not `tool_output`: the summary below holds a
        # version and a byte count, so two reads of different documents at the
        # same version would share a digest and the detector would call the
        # second one a repeat.
        result_sha256=result_hash(read),
        # The read set of the conflict policy: hash of the WHOLE file at this
        # version, so drift detection does not care how the agent paged.
        tool_output={"path": path, "version": version, "content_sha256": whole_hash,
                     # §1.1 needs the COST of retrieval, and a row count cannot be
                     # turned back into bytes after the fact. Over the whole
                     # result, via the shared helper, because the five recorders
                     # are summed together -- see `result_bytes`.
                     "result_bytes": result_bytes(read)},
    )
    return read


def read_file(ctx: ToolContext, path: str, offset: int | None = None,
              limit: int | None = None, *, settings: Settings | None = None) -> FileRead:
    """The public tool. Same shape as `list_files`: see its docstring for the rule.

    `record_step` returns an `AgentStep`, so the hash and version are read off
    plain locals before the commit -- a returned row would be detached and
    expired by the time the caller touched it.
    """
    with ctx.session() as session:
        task = session.get(AgentTask, ctx.task_id)
        if task is None:
            raise ToolError("This agent task no longer exists.")
        result = _read_file(session, task, path, offset, limit,
                            iteration=ctx.iteration, settings=settings or ctx.settings)
        session.commit()
        return result
