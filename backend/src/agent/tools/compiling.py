"""Compiling the staged document, and waiting for it."""
from __future__ import annotations

import time
from dataclasses import dataclass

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


# The tool's own outcome when the wait ran out, which is not a CompileJob
# status: the job is still queued or running and may yet succeed. The
# transcript needs the fact that a compile was ATTEMPTED and gave the agent
# nothing, which is why the timeout path records a step at all.
STATUS_TIMED_OUT = "timed_out"


def _log_diagnostics(job: CompileJob | None, settings: Settings) -> list[Diagnostic]:
    """Every diagnostic in this job's log: deduplicated, ranked, UNCAPPED.

    The cap belongs to the caller, because the two callers want different
    things from the same parse. `read_log` hands the model a ranked top-N;
    `_record_compile` hashes the whole set into the diagnostic signature, and
    hashing the top-N instead would make a run fixing errors 51-80 of 80 hash
    identically three times running and be halted for stagnating while it was
    working.

    `log_path` is RELATIVE to Settings.compile_output_dir (compiles/models.py:76);
    `output_path` resolves it and refuses anything escaping that root. Reading
    it as absolute raises FileNotFoundError. This is why `settings` is a
    parameter rather than a get_settings() call: it carries the root AND the
    read ceiling.

    A missing or unreadable log is the same situation as no compile: an empty
    list, and nothing the model can act on by retrying.

    `source_dir` is left unset: the work directory is torn down after the
    compile, so there is no tree left to locate a missing \\usepackage in.
    """
    if job is None or job.log_path is None:
        return []
    try:
        text = read_log_text(output_path(settings, job.log_path),
                             settings.compile_log_max_bytes)
    except (OSError, ProjectFilesError):
        return []
    return parse_log(text)


def _record_compile(ctx: ToolContext, settings: Settings, *, job_id: int, status: str,
                    error_count: int, duration_ms: int,
                    error: str | None = None) -> None:
    """One transcript row for a compile, in a short transaction of its own.

    Its own, and committed here, because `run_compile` blocks for up to 120s
    and deliberately holds no connection while it waits -- so there is no
    open transaction to put this in. The step lands AFTER the outcome is
    known, so a reader of the transcript never sees a compile claimed that had
    not settled.

    Without this `run_compile` was the only tool recording nothing, and the
    transcript is the system of record: Phase 3 reconstructing a run saw
    edit_file -> read_log with nothing between and could not report the status,
    job id or duration without re-querying CompileJob. `compiles_used` was the
    only trace that a compile had happened at all.
    """
    with ctx.session() as session:
        task = session.get(AgentTask, ctx.task_id)
        if task is None:
            # The run was deleted while the compile ran. Nothing to append to,
            # and raising here would replace the outcome the caller is owed
            # with an error about bookkeeping.
            return
        # The no-progress detector's input, and the reason this reads the log at
        # all: three compiles whose FULL diagnostic set hashes identically are a
        # stall, and `error_count` alone cannot show that -- fifty errors
        # replaced by fifty different ones is the same number and not the same
        # document. None when there is no log to parse (a timeout, or a job that
        # never wrote one), because "no diagnostics" must not read as "the same
        # diagnostics" and halt a run whose problem is a stopped worker.
        diagnostics = _log_diagnostics(session.get(CompileJob, job_id), settings)
        outcome = {"job_id": job_id, "status": status,
                   "error_count": error_count, "duration_ms": duration_ms,
                   "diagnostic_sha256": result_hash(diagnostics) if diagnostics else None}
        record_step(
            session, task, node="tool", iteration=ctx.iteration, tool_name="compile",
            tool_input={},
            tool_output=outcome,
            tool_args_sha256=args_hash({}),
            error=error,
            # Deliberately WITHOUT `job_id` and `duration_ms`: both change on
            # every compile, so including them would make four identical
            # failed builds four novel results and the repeat detector would
            # never see the loop it exists to catch.
            result_sha256=result_hash({"status": status, "error_count": error_count}),
            duration_ms=duration_ms,
        )
        session.commit()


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

    waiting_since = time.monotonic()
    deadline = waiting_since + settings.compile_queue_timeout_seconds
    while True:
        with ctx.session() as session:
            job = session.get(CompileJob, job_id)
            if job is None:
                raise ToolError("This compile job disappeared before it finished.")
            if job.status in TERMINAL_STATUSES:
                # Read off the row inside the transaction and returned as
                # values: the row itself would be detached by the time the
                # caller touched it.
                outcome = CompileOutcome(
                    status=job.status,
                    error_count=job.error_count or 0,
                    duration_ms=job.duration_ms or 0,
                    job_id=job_id,
                )
            else:
                outcome = None

        if outcome is not None:
            _record_compile(ctx, settings, job_id=outcome.job_id, status=outcome.status,
                            error_count=outcome.error_count,
                            duration_ms=outcome.duration_ms)
            return outcome

        if time.monotonic() >= deadline:
            message = (
                f"Compile {job_id} was still waiting after "
                f"{settings.compile_queue_timeout_seconds}s. The build service "
                "may be down; try again, or continue without a compile."
            )
            # Recorded BEFORE the raise, and on this path too: a compile that
            # was attempted and timed out is exactly what a later reader needs
            # to explain why the run carried on without fresh diagnostics.
            # `duration_ms` is the wait, since the job has no duration yet.
            #
            # The message goes in `error` as well as into the raise, which is
            # what `repeated_errors` counts: a run facing a stopped worker
            # times out identically every time, and that is the clearest
            # version of a loop nothing in the result can show.
            _record_compile(
                ctx, settings, job_id=job_id, status=STATUS_TIMED_OUT, error_count=0,
                duration_ms=int((time.monotonic() - waiting_since) * 1000),
                error=message,
            )
            raise ToolError(message, retryable=True)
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
    order), so the only thing added here is the cap -- which is the ONE
    difference from what `_record_compile` hashes, and deliberately so: see
    `_log_diagnostics`.

    No compile is an empty list, not an error: an agent asking for diagnostics
    before compiling has made a sequencing mistake, not hit a failure.
    """
    job = session.exec(
        select(CompileJob)
        .where(CompileJob.agent_task_id == task.id, CompileJob.log_path.is_not(None))
        .order_by(CompileJob.id.desc())
    ).first()

    diagnostics: list[Diagnostic] = _log_diagnostics(job, settings)[:limit]

    record_step(
        session, task, node="tool", iteration=iteration, tool_name="read_log",
        tool_input={"limit": limit},
        tool_args_sha256=args_hash({"limit": limit}),
        # Over the diagnostics themselves, not the job id: the same errors read
        # back off a second compile IS the repeat, and keying on the job would
        # hide it behind a new id every time. `_jsonable` routes each record
        # through `Diagnostic.as_dict`, so the verbatim log the model never
        # sees cannot move the digest either.
        result_sha256=result_hash(diagnostics),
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
