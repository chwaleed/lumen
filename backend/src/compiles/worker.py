from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from uuid import uuid4

from sqlmodel import Session

from src.compiles.log_parser import count_errors, parse_log
from src.compiles.models import (
    STATUS_FAILURE,
    STATUS_SUCCESS,
    STATUS_TIMEOUT,
    TERMINAL_STATUSES,
    CompileJob,
)
from src.compiles.service import (
    ProjectFilesError,
    claim_next_job,
    halt_on_error_for,
    materialise_for_job,
    work_dir_for_job,
    project_source_paths,
    purge_stale_work_dirs,
    reap_stale_jobs,
    resolve_root_tex,
)
from src.core.config import Settings, get_settings
from src.core.security import utc_now
from src.db.session import get_engine
from src.file_entries.models import FileEntry
from src.projects.models import Project

logger = logging.getLogger(__name__)

# compile.sh maps a watchdog kill to 124; see compile/compile.sh.
EXIT_TIMEOUT = 124


def _count_errors(log_text: str, source_dir: Path | None = None) -> int:
    """Count real errors, after follow-on suppression and deduplication."""
    return count_errors(parse_log(log_text, source_dir))


def _cache_dir(settings: Settings, project_id: int) -> Path:
    """Per project, for the same reason the work directory is.

    This used to be one directory shared by every compile on the host. It has to
    be WRITABLE -- measured three ways, luaotfload aborts with "no writeable
    cache path, quiting" if TEXMFVAR or TEXMFCACHE is read-only, and it will not
    read a seeded cache through one variable while writing through the other. So
    a shared cache is a directory every tenant's compile can write and every
    other tenant's compile then reads.

    `openout_any = p` already blocks a document writing there directly, which
    leaves only the allowlisted helpers and luaotfload itself as write vectors
    -- narrow, but ADR 0009 is explicit that the allowlist is not the barrier.
    Splitting it per project costs 251 MB of disk and one 0.6s seed on a
    project's first compile, against a cold build that already takes 12-36s.
    That is cheap enough not to think about it again.
    """
    return Path(settings.compile_cache_dir) / str(project_id)


def run_job(session: Session, job: CompileJob, settings: Settings | None = None) -> CompileJob:
    settings = settings or get_settings()
    project = session.get(Project, job.project_id)
    if project is None:
        return _finish(
            session, job, STATUS_FAILURE, exit_code=None, duration_ms=0,
            failure_reason="This project no longer exists.",
        )

    work_dir = work_dir_for_job(settings, job)
    started = time.monotonic()

    try:
        paths = materialise_for_job(session, job, project, settings, work_dir)
        root_path = None
        if job.root_file_id is not None:
            chosen = session.get(FileEntry, job.root_file_id)
            if chosen is not None:
                root_path = dict(
                    (entry.id, path) for entry, path in project_source_paths(session, project)
                ).get(chosen.id)
        root_tex = resolve_root_tex(paths, root_path)
    except ProjectFilesError as exc:
        logger.warning("compile job %s could not be materialised: %s", job.id, exc)
        # The one failure class with no log to read: the build never started.
        # Without this the user gets a red badge and an empty problem list.
        return _finish(
            session, job, STATUS_FAILURE, exit_code=None,
            duration_ms=int((time.monotonic() - started) * 1000),
            failure_reason=str(exc),
        )

    cache_dir = _cache_dir(settings, project.id)
    container_name = f"lumen-compile-{job.id}-{uuid4().hex[:8]}"
    job.container_name = container_name
    session.add(job)
    session.commit()

    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [
            settings.compile_script,
            "--name", container_name,
            "--work", str(work_dir),
            "--root", root_tex,
            "--engine", job.engine,
            "--deadline", str(settings.compile_timeout_seconds),
            "--cpus", settings.compile_cpus,
            "--mem", settings.compile_memory,
            "--cache", str(cache_dir),
            # Kept in this one list with the other per-job arguments: a second
            # place to append to the argv is a second place to forget.
            *(["--halt-on-error"] if halt_on_error_for(job) else []),
        ],
        capture_output=True,
        text=True,
        # The container has its own deadline; this is only a backstop for a wedged
        # docker client, so it must be longer than the container's.
        timeout=settings.compile_timeout_seconds * 3,
        # The worker's own environment is inherited so `docker` stays on PATH.
        # This does not widen what the document can read: compile.sh passes only
        # the TEXMF* variables into the container, which verify.sh checks.
        env={
            **os.environ,
            "LUMEN_TEX_IMAGE": settings.tex_image,
            "LUMEN_SECOPT": settings.compile_security_opt,
        },
    )
    duration_ms = int((time.monotonic() - started) * 1000)

    stem = Path(root_tex).with_suffix("")
    produced = _collect_outputs(settings, job, work_dir, stem)
    log_text = ""
    if produced.get("log"):
        log_text = (Path(settings.compile_output_dir) / produced["log"]).read_text(
            encoding="utf-8", errors="replace"
        )

    error_count = _count_errors(log_text, work_dir) if log_text else None

    if result.returncode == EXIT_TIMEOUT:
        status = STATUS_TIMEOUT
        reason = (
            f"The compile ran longer than {settings.compile_timeout_seconds} seconds "
            "and was stopped. A runaway macro or an infinite loop is the usual cause."
        )
    elif produced.get("pdf") and result.returncode == 0:
        status, reason = STATUS_SUCCESS, None
    else:
        status = STATUS_FAILURE
        reason = _failure_reason(result, log_text, error_count)

    return _finish(
        session, job, status,
        exit_code=result.returncode,
        duration_ms=duration_ms,
        error_count=error_count,
        failure_reason=reason,
        **produced,
    )


def _failure_reason(
    result: "subprocess.CompletedProcess[str]", log_text: str, error_count: int | None
) -> str | None:
    """Why a build failed, when the log alone will not tell the user.

    None when the log already explains it -- the problem list is a better
    answer than a sentence, and repeating it would just be noise.
    """
    if error_count:
        return None

    if not log_text:
        # No log at all means TeX never ran: a missing image, a container that
        # could not start, a disk that is full.
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        tail = detail[-1][:300] if detail else ""
        return (
            "The build service could not run this compile"
            + (f": {tail}" if tail else ".")
        )

    return (
        f"The compiler exited with code {result.returncode} but reported no errors "
        "we could parse. The full log is under the Log tab."
    )


def _collect_outputs(
    settings: Settings, job: CompileJob, work_dir: Path, stem: Path
) -> dict[str, str]:
    out_root = Path(settings.compile_output_dir) / str(job.id)
    out_root.mkdir(parents=True, exist_ok=True)
    produced: dict[str, str] = {}
    for key, suffix in (("pdf", ".pdf"), ("log", ".log"), ("synctex", ".synctex.gz")):
        source = work_dir / f"{stem}{suffix}"
        if source.exists():
            target = out_root / source.name
            shutil.copy2(source, target)
            produced[key] = str(target.relative_to(settings.compile_output_dir))
    return produced


def _finish(
    session: Session,
    job: CompileJob,
    status: str,
    *,
    exit_code: int | None,
    duration_ms: int,
    error_count: int | None = None,
    failure_reason: str | None = None,
    pdf: str | None = None,
    log: str | None = None,
    synctex: str | None = None,
) -> CompileJob:
    # A cancellation landed while this compile was running: keep it. Overwriting
    # it with the failure its own kill produced would report something untrue.
    session.refresh(job)
    if job.status not in TERMINAL_STATUSES:
        job.status = status
    job.exit_code = exit_code
    job.duration_ms = duration_ms
    job.failure_reason = failure_reason
    job.error_count = error_count
    job.pdf_path = pdf
    job.log_path = log
    job.synctex_path = synctex
    job.finished_at = utc_now()
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def run_once(settings: Settings | None = None) -> CompileJob | None:
    """Claim and run a single job. Returns None when the queue is empty."""
    settings = settings or get_settings()
    with Session(get_engine(settings)) as session:
        job = claim_next_job(session, settings)
        if job is None:
            return None
        return run_job(session, job, settings)


def main() -> None:  # pragma: no cover - process entrypoint
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = get_settings()
    logger.info("compile worker started, image=%s", settings.tex_image)
    while True:
        try:
            with Session(get_engine(settings)) as session:
                reaped = reap_stale_jobs(session, settings)
                if reaped:
                    logger.warning("reaped %s stale job(s)", reaped)
            job = run_once(settings)
            if job is not None:
                # Only after a job: a work directory can appear only because one
                # ran, so this is rate-matched to the growth and an idle worker
                # pays nothing for it.
                with Session(get_engine(settings)) as session:
                    purged = purge_stale_work_dirs(session, settings)
                if purged:
                    logger.info("purged %s stale work dir(s)", purged)
        except Exception:
            logger.exception("compile worker iteration failed")
            job = None
        if job is None:
            time.sleep(settings.compile_poll_seconds)
        else:
            logger.info(
                "job %s %s in %sms (exit=%s, errors=%s)",
                job.id, job.status, job.duration_ms, job.exit_code, job.error_count,
            )


if __name__ == "__main__":  # pragma: no cover
    main()
