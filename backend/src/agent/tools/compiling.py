"""Compiling the staged document, and waiting for it."""
from __future__ import annotations

import time
from dataclasses import dataclass

from sqlmodel import Session, select

from src.agent.models import AgentTask
from src.agent.tools.base import ToolContext, ToolError, record_step, result_bytes
from src.compiles.log_parser import Diagnostic, parse_log
from src.compiles.models import TERMINAL_STATUSES, CompileJob
from src.compiles.service import create_job, output_path, read_log_text
from src.core.config import Settings
from src.projects.models import Project
from src.shared.project_files import ProjectFilesError

# How long to wait between status reads. A constant rather than a setting: the
# agent compile has its own slot so the wait is normally short, and a value no
# deployment would ever want to change is not configuration.
_POLL_SECONDS = 0.2


@dataclass(frozen=True)
class CompileOutcome:
    status: str
    error_count: int
    duration_ms: int
    job_id: int


def _insert_job(session: Session, task: AgentTask) -> int:
    """Queue one agent compile and spend a unit of the task's compile budget.

    Both in one transaction, and the budget is spent on INSERT rather than on
    settle: a compile that started and then timed out has consumed the capacity
    whether or not it produced a PDF, and charging only successes would let a
    run facing a stopped worker retry without limit. It counts against
    `compiles`, never `iterations`.

    `--halt-on-error` needs nothing here -- `halt_on_error_for` derives it from
    `agent_task_id`, so passing the id is what makes it true.

    Returns the id, not the row: the caller closes this session, which would
    leave an ORM instance detached and expired.
    """
    project = session.get(Project, task.project_id)
    if project is None:
        raise ToolError("This project no longer exists.")
    # Mutated before create_job, because create_job's commit is the transaction
    # the job row lands in and this has to land with it.
    task.compiles_used += 1
    session.add(task)
    return create_job(session, project, agent_task_id=task.id).id


def run_compile(ctx: ToolContext, settings: Settings | None = None) -> CompileOutcome:
    """Compile the project through the overlay and block until it settles.

    Named `run_compile` because `compile` is a builtin and `tools/__init__.py`
    re-exports every tool into one namespace. The model-facing name is `compile`.

    The one tool that uses several short transactions instead of the single
    wrapper in `files.py`: it waits up to `compile_queue_timeout_seconds` (120s)
    and must not hold a pooled connection while it does. So the job is inserted
    and committed, that session is closed, and each poll opens its own.

    A timeout raises a RETRYABLE ToolError. With its own concurrency slot an
    agent compile should rarely queue at all, so reaching the timeout means the
    compile worker is not running -- which the model can see and react to, and
    which must not end the whole run. Only the ceilings do that.
    """
    settings = settings or ctx.settings

    with ctx.session() as session:
        task = session.get(AgentTask, ctx.task_id)
        if task is None:
            raise ToolError("This agent task no longer exists.")
        job_id = _insert_job(session, task)
        session.commit()

    deadline = time.monotonic() + settings.compile_queue_timeout_seconds
    while True:
        with ctx.session() as session:
            job = session.get(CompileJob, job_id)
            if job is None:
                raise ToolError("This compile job disappeared before it finished.")
            if job.status in TERMINAL_STATUSES:
                # Read off the row inside the transaction and returned as
                # values: the row itself would be detached by the time the
                # caller touched it.
                return CompileOutcome(
                    status=job.status,
                    error_count=job.error_count or 0,
                    duration_ms=job.duration_ms or 0,
                    job_id=job_id,
                )

        if time.monotonic() >= deadline:
            raise ToolError(
                f"Compile {job_id} was still waiting after "
                f"{settings.compile_queue_timeout_seconds}s. The build service "
                "may be down; try again, or continue without a compile.",
                retryable=True,
            )
        time.sleep(_POLL_SECONDS)


def _read_log(
    session: Session,
    task: AgentTask,
    limit: int,
    *,
    iteration: int = 0,
    settings: Settings,
) -> list[Diagnostic]:
    """The top `limit` diagnostics from this task's last compile that left a log.

    Scoped on `agent_task_id`, or the agent reads a human compile of the same
    project -- which describes different source, so every line number it reports
    is about a document this run never typeset. `log_path` being set is what
    makes a job readable at all, so it also excludes the queued and running ones.

    `parse_log` already deduplicates and ranks (errors first, then TeX's own
    order), so the only thing added here is the cap.

    No compile is an empty list, not an error: an agent asking for diagnostics
    before compiling has made a sequencing mistake, not hit a failure.
    """
    job = session.exec(
        select(CompileJob)
        .where(CompileJob.agent_task_id == task.id, CompileJob.log_path.is_not(None))
        .order_by(CompileJob.id.desc())
    ).first()

    diagnostics: list[Diagnostic] = []
    if job is not None:
        # `log_path` is RELATIVE to Settings.compile_output_dir (compiles/models.py:76);
        # `output_path` resolves it and refuses anything escaping that root. Reading it
        # as absolute raises FileNotFoundError. This is why `settings` is a parameter
        # rather than a get_settings() call: it carries the root AND the read ceiling.
        try:
            text = read_log_text(output_path(settings, job.log_path),
                                 settings.compile_log_max_bytes)
        except (OSError, ProjectFilesError):
            # A missing or unreadable log is the same situation as no compile:
            # nothing to report, and nothing the model can act on by retrying.
            text = ""
        # `source_dir` is left unset: the work directory is torn down after the
        # compile, so there is no tree left to locate a missing \usepackage in.
        diagnostics = parse_log(text)[:limit]

    record_step(
        session, task, node="tool", iteration=iteration, tool_name="read_log",
        tool_input={"limit": limit},
        tool_output={"job_id": None if job is None else job.id,
                     "diagnostics": len(diagnostics),
                     # §1.1 needs the cost of retrieval, and a count cannot be
                     # turned back into bytes after the fact. The shared helper
                     # serialises a Diagnostic through its own `as_dict`, which
                     # omits `raw` -- so the number counts what the model is
                     # given and not the log text this tool refuses to hand it.
                     "result_bytes": result_bytes(diagnostics)},
    )
    return diagnostics


def read_log(ctx: ToolContext, limit: int = 20, *,
             settings: Settings | None = None) -> list[Diagnostic]:
    """The public tool. Same shape as `files.py`'s: see `list_files` for the rule.

    THE AGENT NEVER SEES THE RAW LOG, and that is a security decision as much as
    a token one. `\\typeout`, `\\message`, `\\GenericWarning` and `\\PackageError`
    put attacker-chosen text VERBATIM into `main.log`, which is one of only two
    untrusted channels feeding the model. `Diagnostic` records are a narrower
    channel than log text, so only they cross out of here.

    `Diagnostic` is a plain dataclass, so returning them past the closed session
    is safe -- nothing here holds an ORM row.
    """
    with ctx.session() as session:
        task = session.get(AgentTask, ctx.task_id)
        if task is None:
            raise ToolError("This agent task no longer exists.")
        result = _read_log(session, task, limit, iteration=ctx.iteration,
                           settings=settings or ctx.settings)
        session.commit()
        return result
