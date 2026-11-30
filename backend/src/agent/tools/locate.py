"""PDF page to source position, read from the last compile's SyncTeX.

Page numbers do not exist in the source -- TeX decides them at typeset time, so
no amount of searching finds "page 42". SyncTeX is exactly the PDF-to-source
index, and Lumen has produced it since compile.sh started passing -synctex=1;
nothing consumed it until now. It is exact, not approximate: no similarity
threshold, no false positives.
"""
from __future__ import annotations

import gzip
import re
from dataclasses import dataclass
from pathlib import Path

from sqlmodel import Session, select

from src.agent.models import AgentTask
from src.agent.tools.base import (
    ToolContext,
    ToolError,
    args_hash,
    record_step,
    result_bytes,
    result_hash,
)
from src.compiles.models import STATUS_SUCCESS, CompileJob
from src.compiles.service import output_path
from src.core.config import Settings
from src.file_entries.models import FileEntry
from src.file_snapshots.models import FileSnapshot
from src.projects.models import Project
from src.shared.project_files import ProjectFilesError, project_source_paths

_INPUT = re.compile(rb"^Input:(\d+):(.*)$")
# Only the tag and line matter; the x,y that follow are for the viewer.
_RECORD = re.compile(rb"^[hvxkg$\[\(]+(\d+),(\d+)")


@dataclass(frozen=True)
class Located:
    positions: list[tuple[str, tuple[int, int]]]
    stale: bool
    reason: str | None


def parse_synctex(raw: bytes, page: int) -> list[tuple[str, int]]:
    """(work-directory path, line) pairs recorded for `page`.

    Pure, so it is testable against a fixture string with no Docker. Tolerant of
    a truncated file: a killed compile leaves a half-written synctex, and a
    crash here would turn a degraded answer into a failed run.
    """
    inputs: dict[int, str] = {}
    found: list[tuple[str, int]] = []
    current: int | None = None

    for line in raw.split(b"\n"):
        matched_input = _INPUT.match(line)
        if matched_input is not None:
            inputs[int(matched_input.group(1))] = matched_input.group(2).decode(
                "utf-8", errors="replace"
            )
            continue
        if line.startswith(b"{") and line[1:].strip().isdigit():
            current = int(line[1:].strip())
            continue
        if line.startswith(b"}"):
            current = None
            continue
        if current != page:
            continue
        record = _RECORD.match(line)
        if record is not None:
            tag, source_line = int(record.group(1)), int(record.group(2))
            if tag in inputs:
                found.append((inputs[tag], source_line))

    return found


def _last_agent_compile(session: Session, task: AgentTask) -> CompileJob | None:
    """This task's most recent successful compile. Never a human's.

    A human compile of the same project describes different source, so reading
    it would map pages to lines that were never typeset together.
    """
    return session.exec(
        select(CompileJob)
        .where(CompileJob.agent_task_id == task.id, CompileJob.status == STATUS_SUCCESS)
        .order_by(CompileJob.id.desc())
    ).first()


def _locate(
    session: Session,
    task: AgentTask,
    page: int,
    *,
    iteration: int = 0,
    settings: Settings,
) -> Located:
    args = {"page": page}

    def recorded(located: Located) -> Located:
        """One recorder for all three returns, because there are three.

        `locate` used to record only on its answering path, so a run that asked
        before any compile existed left no transcript row and a reconstructed
        run could not show the agent had asked at all.

        `error` stays unset on every one of them. "You have not compiled yet"
        is an answer the agent acts on, not a failure, and §8's error-repeat
        brake keys on `(tool_name, args, error)` -- recording these as errors
        would turn four benign pre-compile locates into a halt. The reason goes
        in `tool_output`, where it is visible without being a fault.
        """
        record_step(session, task, node="tool", iteration=iteration,
                    tool_name="locate", tool_input=args,
                    tool_args_sha256=args_hash(args),
                    result_sha256=result_hash(located),
                    # Over the whole result through the shared helper: `reason`
                    # is prose the model reads and pays for, and a repr of the
                    # tuples alone counted neither it nor the Python
                    # punctuation honestly.
                    tool_output={"positions": len(located.positions),
                                 "stale": located.stale,
                                 "reason": located.reason,
                                 "result_bytes": result_bytes(located)})
        return located

    job = _last_agent_compile(session, task)
    if job is None or not job.synctex_path:
        return recorded(Located([], True, "This task has not compiled yet, so there "
                                          "is no page index. Compile first, then "
                                          "locate."))

    project = session.get(Project, task.project_id)
    # Keyed by "/" + the project-relative path so the endswith below is anchored
    # at a path separator: unanchored, "/work/agent-7/xmain.tex" would resolve to
    # "main.tex" and map a page to a file that produced none of it.
    by_workdir = {
        "/" + Path(rel).as_posix(): rel
        for _, rel in project_source_paths(session, project)
    }

    # `synctex_path` is RELATIVE to Settings.compile_output_dir (compiles/models.py:76),
    # and `output_path` is what resolves it -- it also refuses anything escaping that
    # root. Reading it as an absolute path raises FileNotFoundError, which the
    # `except OSError` below would then swallow, so locate would report "could not be
    # read" forever and the cause would be invisible. This is why `settings` is a
    # parameter: a get_settings() here would be the one place a tool guessed its own
    # configuration.
    try:
        raw = gzip.decompress(output_path(settings, job.synctex_path).read_bytes())
    except (OSError, gzip.BadGzipFile, ProjectFilesError) as exc:
        return recorded(
            Located([], True,
                    f"The page index for this task could not be read: {exc}"))

    spans: dict[str, list[int]] = {}
    for workdir_path, line in parse_synctex(raw, page):
        # SyncTeX records work-directory paths; map back by the project-relative
        # tail, which is the same list materialise_project wrote. Task 1 moved an
        # agent's job to work/agent-<task_id>/, so the prefix is not the project id.
        posix = Path(workdir_path).as_posix()
        rel = next((r for w, r in by_workdir.items() if posix.endswith(w)), None)
        if rel is None and posix in by_workdir.values():
            # latexmk runs inside the work directory, so it can record "./main.tex".
            rel = posix
        if rel is not None:
            spans.setdefault(rel, []).append(line)

    positions = [(path, (min(lines), max(lines))) for path, lines in sorted(spans.items())]

    # Scoped to THIS project. Unscoped, any other project's save would flag this
    # run stale and send the agent off to re-compile for nothing.
    newest_snapshot = session.exec(
        select(FileSnapshot.created_at)
        .join(FileEntry, FileEntry.id == FileSnapshot.file_id)
        .where(FileEntry.project_id == task.project_id)
        .order_by(FileSnapshot.created_at.desc())
    ).first()
    stale = bool(newest_snapshot and job.created_at and newest_snapshot > job.created_at)

    return recorded(Located(
        positions=positions,
        stale=stale,
        reason=("The file has changed since this page index was built; line numbers "
                "may have moved." if stale else None),
    ))


def locate(ctx: ToolContext, page: int, *, settings: Settings | None = None) -> Located:
    """The public tool. The wrapper owns the transaction; `_locate` does the work.

    The private half never takes `ctx` and returns plain data -- see the contract
    on `list_files`: `expire_on_commit` is True and this `with` block closes the
    session, so an ORM row handed back here would be detached and expired before
    the caller read a single attribute.
    """
    with ctx.session() as session:
        task = session.get(AgentTask, ctx.task_id)
        if task is None:
            raise ToolError("This agent task no longer exists.")
        result = _locate(session, task, page, iteration=ctx.iteration,
                         settings=settings or ctx.settings)
        session.commit()
        return result
