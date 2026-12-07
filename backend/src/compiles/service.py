from __future__ import annotations

import shutil

from collections.abc import Callable, Mapping
from pathlib import Path

from datetime import datetime, timedelta

from sqlmodel import Session, func, select

from src.agent.overlay import overlay_creates, overlay_resolver
from src.compiles.models import (
    DEFAULT_ENGINE,
    ENGINES,
    STATUS_QUEUED,
    STATUS_RUNNING,
    TERMINAL_STATUSES,
    CompileJob,
)
from src.core.config import Settings, get_settings
from src.core.security import utc_now
from src.file_entries.models import FileEntry
from src.file_snapshots.models import FileSnapshot
from src.file_snapshots.service import get_latest_file_snapshot
from src.projects.models import Project
from src.shared.project_files import (
    ProjectFilesError,
    fetch_uploaded_bytes,
    project_source_paths,
    safe_component,
)

MANIFEST_NAME = ".lumen-manifest"
# A work directory is named after what owns it, and the prefix is what tells the
# two apart: `agent-<task_id>` against a bare `<project_id>`. Written by
# `work_dir_for_job` and read back by `purge_stale_work_dirs`.
AGENT_WORK_PREFIX = "agent-"
# How many queued jobs to consider before giving up on finding one whose owner is
# under their concurrency limit.
_CLAIM_CANDIDATES = 50
TEX_SUFFIXES = (".tex", ".ltx")

def materialise_project(
    session: Session,
    project: Project,
    settings: Settings,
    work_dir: Path,
    content_resolver: Callable[[FileEntry], str | None] | None = None,
    extra_files: Mapping[str, str] | None = None,
) -> list[str]:
    """Write the project's current files into work_dir, and return their paths.

    work_dir is reused across compiles so latexmk's .aux and .fdb_latexmk survive;
    anything materialised by a previous run and since deleted is pruned, while
    latexmk's own artifacts are left alone.

    `extra_files` maps a project-relative path to content for files that have no
    `FileEntry` at all, which `content_resolver` cannot reach because it is keyed
    on one. The agent stages new files that way. A path already written from the
    project wins: the project is the thing being compiled, and accept conflicts
    such a row anyway, so preferring the staged content would show a file
    replaced by text that is certain never to be applied.

    `content_resolver` lets a caller substitute the text of a file without this
    module knowing why. The agent uses it to compile staged edits that are not in
    the project yet; returning None means "no opinion, use the latest snapshot".
    Consulted only for snapshot-backed files -- an S3-backed asset has no
    snapshot to override, which is also why the agent cannot edit one.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []

    for entry, rel_path in project_source_paths(session, project):
        target = work_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        if entry.file_url:
            data = fetch_uploaded_bytes(entry.file_url, settings)
            if not target.exists() or target.read_bytes() != data:
                target.write_bytes(data)
        else:
            content = content_resolver(entry) if content_resolver else None
            if content is None:
                snapshot = get_latest_file_snapshot(session, entry.id)
                content = "" if snapshot is None else snapshot.content
            # Only rewrite changed files: an unchanged mtime keeps latexmk from
            # redoing work it has already done.
            if not target.exists() or target.read_text(encoding="utf-8", errors="replace") != content:
                target.write_text(content, encoding="utf-8")
        written.append(rel_path)

    for rel_path, content in (extra_files or {}).items():
        # These never went through the entry walk, and the paths ultimately came
        # from a model, so they get the same per-segment validation: without it
        # '../escape.tex' would write outside the work directory.
        for segment in rel_path.split("/"):
            safe_component(segment)
        # The project wins. Listed in the manifest either way, so a later compile
        # without the create prunes the file instead of leaving it behind to be
        # found by an \input that is no longer staged.
        if rel_path not in written:
            target = work_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists() or target.read_text(encoding="utf-8", errors="replace") != content:
                target.write_text(content, encoding="utf-8")
            written.append(rel_path)

    _prune_removed(work_dir, written)
    return written


def _prune_removed(work_dir: Path, written: list[str]) -> None:
    manifest = work_dir / MANIFEST_NAME
    previous = (
        manifest.read_text(encoding="utf-8").splitlines() if manifest.exists() else []
    )
    for stale in set(previous) - set(written):
        path = work_dir / stale
        if path.is_file():
            path.unlink()
    manifest.write_text("\n".join(written), encoding="utf-8")


def resolve_root_tex(paths: list[str], root_file_path: str | None = None) -> str:
    """Pick the file to compile: the chosen one, else main.tex, else any .tex."""
    if root_file_path and root_file_path in paths:
        return root_file_path
    tex = [p for p in paths if p.lower().endswith(TEX_SUFFIXES)]
    if not tex:
        raise ProjectFilesError("Project contains no .tex file to compile.")
    for candidate in tex:
        if candidate.lower() == "main.tex":
            return candidate
    # Shallowest, then alphabetical, so a root file beats a chapter.
    return sorted(tex, key=lambda p: (p.count("/"), p))[0]


def project_engine(project: Project) -> str:
    engine = getattr(project, "engine", None) or DEFAULT_ENGINE
    return engine if engine in ENGINES else DEFAULT_ENGINE


def create_job(
    session: Session,
    project: Project,
    *,
    root_file_id: int | None = None,
    agent_task_id: int | None = None,
) -> CompileJob:
    job = CompileJob(
        project_id=project.id,
        root_file_id=root_file_id,
        engine=project_engine(project),
        status=STATUS_QUEUED,
        # Set here rather than by the caller after the fact, so a job can never
        # exist briefly without the id that decides whether it sees the overlay.
        agent_task_id=agent_task_id,
    )
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def work_dir_for_job(settings: Settings, job: CompileJob) -> Path:
    """Where this job materialises and compiles.

    Per project for a human's compile, deliberately: the surviving .aux and
    .fdb_latexmk are what make a rebuild ~7s instead of ~36s.

    An agent's gets `agent-<task_id>` instead, because deciding the overlay
    correctly is worthless if both kinds of job write into one directory. The
    user pressing Compile during a review would materialise the project over the
    staged edits and `_prune_removed` would unlink the staged creates -- out of a
    directory an agent's latexmk is reading -- and the reverse interleaving puts
    the agent's staged text into the user's own PDF. A run also warms its own
    .aux rather than fighting another run's. One of the four isolation mechanisms
    in docs/features/agent/design.md, none of which is "the code is careful".

    Which is also why the agent's is the one that grows without bound -- a
    project reuses its directory for ever, a task gets a new one and never comes
    back. `purge_stale_work_dirs` is what reaps them.
    """
    if job.agent_task_id is not None:
        return Path(settings.compile_work_dir) / f"{AGENT_WORK_PREFIX}{job.agent_task_id}"
    return Path(settings.compile_work_dir) / str(job.project_id)


def purge_stale_work_dirs(
    session: Session, settings: Settings, now: datetime | None = None
) -> int:
    """Delete every work directory whose owner is gone or long finished.

    `work_dir_for_job` creates these and, until this existed, nothing removed
    one. The growth is not symmetric: a project reuses `<project_id>` on every
    compile, so those are bounded by the number of projects, while an agent task
    gets a fresh `agent-<task_id>` and the count rises with every run for ever.
    Both leak at the far end anyway -- deleting a project or a task orphans its
    directory with nobody left who could ask for it.

    So the rule is ownership, not age alone. A directory survives while the row
    that owns it does and is still worth reading from:

    - `<project_id>`: while the project exists. It IS the latexmk cache that
      makes a rebuild ~7s instead of ~36s (ADR 0010), so an existing project's
      is never a candidate however old.
    - `agent-<task_id>`: while the task is non-terminal, or terminal and
      finished within `agent_step_payload_retention_days`.

    Terminal alone would be too eager. The log endpoint resolves a diagnostic's
    relative paths against this directory (`compiles/router.py`), so a review the
    user is still reading needs it -- and the PDF, the log and the synctex were
    copied into `compile_output_dir` by `_collect_outputs` before the job
    finished, which is what makes the directory droppable at all.

    The window is the sweeper's own `agent_step_payload_retention_days` rather
    than a knob of its own: it already means "how long a terminal task's bulk is
    kept", and a work directory is that task's bulk on disk. One window to tune,
    and a sweep that nulls the step payloads of a task whose directory it left
    behind would be the confusing combination.

    Ids are read in one SELECT each and the decision is made in Python, which is
    safe here for the reason `sweeper.py`'s is not: the thing being changed is
    the filesystem, not a row, so there is no read-modify-write to race. Two
    workers purging at once both call `rmtree` on the same doomed directory and
    `ignore_errors` absorbs the loser.

    Returns the number of directories removed.
    """
    root = Path(settings.compile_work_dir)
    if not root.is_dir():
        return 0

    from src.agent.models import TASK_TERMINAL_STATUSES, AgentTask

    cutoff = (now or utc_now()) - timedelta(
        days=settings.agent_step_payload_retention_days
    )
    # Let the database do the comparison. On SQLite a `DateTime(timezone=True)`
    # column comes back naive and comparing it to an aware `now` in Python
    # raises -- the same trap sweeper.py's module docstring records.
    live_tasks = set(session.exec(
        select(AgentTask.id).where(
            ~AgentTask.status.in_(TASK_TERMINAL_STATUSES)
            | AgentTask.finished_at.is_(None)
            | (AgentTask.finished_at >= cutoff)
        )
    ).all())
    live_projects = set(session.exec(select(Project.id)).all())

    removed = 0
    for path in root.iterdir():
        if not path.is_dir():
            continue
        name = path.name
        if name.startswith(AGENT_WORK_PREFIX):
            owner, live = name[len(AGENT_WORK_PREFIX):], live_tasks
        else:
            owner, live = name, live_projects
        # Anything this module did not name is somebody else's: leave it.
        if not owner.isdigit() or int(owner) in live:
            continue
        shutil.rmtree(path, ignore_errors=True)
        removed += 1
    return removed


def halt_on_error_for(job: CompileJob) -> bool:
    """Whether this job wants latexmk to stop at the first error.

    Derived from `agent_task_id` rather than stored, because the spec asks for
    --halt-on-error on agent compiles specifically and a column would be a
    second way to say the same thing -- one that could disagree with the first.
    An agent reads the first error and fixes it; a human wants the whole list.
    """
    return job.agent_task_id is not None


def materialise_for_job(
    session: Session,
    job: CompileJob,
    project: Project,
    settings: Settings,
    work_dir: Path,
) -> list[str]:
    """Materialise for one job, through the overlay when the job is an agent's.

    The resolver and extra_files existed from Phase 1 and nothing passed them, so
    an agent compile typeset the project without the staged edits -- the function
    worked and the path did not exist.
    """
    if job.agent_task_id is None:
        return materialise_project(session, project, settings, work_dir)
    return materialise_project(
        session, project, settings, work_dir,
        content_resolver=overlay_resolver(session, job.agent_task_id),
        extra_files=overlay_creates(session, job.agent_task_id),
    )


def running_jobs_per_user_split(session: Session) -> dict[int, tuple[int, int]]:
    """In-flight compiles per user, as (interactive, agent).

    Counted in Python rather than with a CASE in the GROUP BY, because the same
    query has to run on SQLite in the suite and Postgres in production, and a
    two-column fold is cheaper to read than a dialect-safe CASE.
    """
    rows = session.exec(
        select(Project.user_id, CompileJob.agent_task_id)
        .join(CompileJob, CompileJob.project_id == Project.id)
        .where(CompileJob.status == STATUS_RUNNING)
    ).all()
    out: dict[int, tuple[int, int]] = {}
    for user_id, agent_task_id in rows:
        interactive, agent = out.get(user_id, (0, 0))
        if agent_task_id is None:
            out[user_id] = (interactive + 1, agent)
        else:
            out[user_id] = (interactive, agent + 1)
    return out


def running_jobs_per_user(session: Session) -> dict[int, int]:
    """How many compiles each user currently has in flight.

    Kept as a wrapper over the split rather than changed in place: it has
    existing consumers that want a plain count, and this way there is still
    exactly one query behind both.
    """
    return {user: interactive + agent
            for user, (interactive, agent) in running_jobs_per_user_split(session).items()}


def claim_next_job(session: Session, settings: Settings | None = None) -> CompileJob | None:
    """Take the oldest queued job its owner is allowed to run, or None.

    Postgres is the queue. `FOR UPDATE SKIP LOCKED` lets several workers pull from
    one table without coordinating, which is why this needs no Redis: the job row
    is already the source of truth the API polls, and a second store could only
    disagree with it.

    The per-user limit is applied in two steps rather than one join. Postgres
    refuses `FOR UPDATE` against the nullable side of an outer join, and that
    path could not be covered by a suite that runs on SQLite -- so candidates are
    read first, filtered in Python, and only the chosen row is locked.

    The limit is per partition: `compile_max_concurrent_per_user` interactive
    compiles PLUS `agent_max_concurrent_compiles_per_user` agent ones, so a
    user's ceiling is three rather than two. Deliberate. Sharing one pool would
    let a running agent starve the user's own Compile button -- the one thing
    they are most likely to press while watching the agent work -- and the
    alternative to the extra slot is a feature that makes the editor feel broken
    while it runs.
    """
    settings = settings or get_settings()
    interactive_limit = settings.compile_max_concurrent_per_user
    agent_limit = settings.agent_max_concurrent_compiles_per_user

    candidates = session.exec(
        select(CompileJob.id, Project.user_id, CompileJob.agent_task_id)
        .join(Project, Project.id == CompileJob.project_id)
        .where(CompileJob.status == STATUS_QUEUED)
        .order_by(CompileJob.created_at, CompileJob.id)
        .limit(_CLAIM_CANDIDATES)
    ).all()
    if not candidates:
        return None

    in_flight = running_jobs_per_user_split(session)
    chosen_id: int | None = None
    for job_id, user_id, agent_task_id in candidates:
        interactive, agent = in_flight.get(user_id, (0, 0))
        if agent_task_id is None:
            if interactive < interactive_limit:
                chosen_id = job_id
                break
        elif agent < agent_limit:
            chosen_id = job_id
            break

    # Every queued job belongs to a user already at their limit: leave them all
    # queued rather than starving the fleet, and try again on the next tick.
    if chosen_id is None:
        return None

    statement = select(CompileJob).where(
        CompileJob.id == chosen_id, CompileJob.status == STATUS_QUEUED
    )
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        statement = statement.with_for_update(skip_locked=True)

    job = session.exec(statement).first()
    # Another worker claimed it between the read and the lock.
    if job is None:
        return None

    job.status = STATUS_RUNNING
    job.started_at = utc_now()
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def project_size_bytes(session: Session, project_id: int) -> int:
    """Total bytes a compile would materialise: uploaded assets plus live text.

    Only the newest snapshot of each file counts -- the history is append-only
    and is not written to disk.
    """
    uploaded = session.exec(
        select(func.coalesce(func.sum(FileEntry.size_bytes), 0)).where(
            FileEntry.project_id == project_id
        )
    ).one()

    newest = (
        select(FileSnapshot.file_id, func.max(FileSnapshot.version).label("version"))
        .join(FileEntry, FileEntry.id == FileSnapshot.file_id)
        .where(FileEntry.project_id == project_id)
        .group_by(FileSnapshot.file_id)
        .subquery()
    )
    text = session.exec(
        select(func.coalesce(func.sum(func.length(FileSnapshot.content)), 0)).join(
            newest,
            (FileSnapshot.file_id == newest.c.file_id)
            & (FileSnapshot.version == newest.c.version),
        )
    ).one()

    return int(uploaded or 0) + int(text or 0)


def ensure_project_fits(session: Session, project_id: int, settings: Settings) -> None:
    """Reject an oversized project at submit, not after a worker has fetched it."""
    from fastapi import status as http_status

    from src.shared.project_access import projects_exception

    size = project_size_bytes(session, project_id)
    if size > settings.compile_max_project_bytes:
        limit_mb = settings.compile_max_project_bytes // (1024 * 1024)
        raise projects_exception(
            f"This project is {size // (1024 * 1024)} MB, past the {limit_mb} MB compile limit.",
            http_status.HTTP_413_CONTENT_TOO_LARGE,
        )


def queue_stats(session: Session) -> dict:
    """Depth, oldest wait and recent throughput.

    Queue depth backing up is the signal to add workers -- a far better one than
    a user count. See docs/features/agent/vision.md.
    """
    from datetime import timedelta

    now = utc_now()
    depth = int(
        session.exec(
            select(func.count(CompileJob.id)).where(CompileJob.status == STATUS_QUEUED)
        ).one()
        or 0
    )
    running = int(
        session.exec(
            select(func.count(CompileJob.id)).where(CompileJob.status == STATUS_RUNNING)
        ).one()
        or 0
    )
    oldest_queued = session.exec(
        select(func.min(CompileJob.created_at)).where(CompileJob.status == STATUS_QUEUED)
    ).one()

    window_start = now - timedelta(minutes=1)
    finished_rows = session.exec(
        select(CompileJob.status, CompileJob.duration_ms).where(
            CompileJob.finished_at.is_not(None), CompileJob.finished_at >= window_start
        )
    ).all()
    durations = sorted(d for _, d in finished_rows if d is not None)

    def wait_seconds() -> float | None:
        if oldest_queued is None:
            return None
        oldest = oldest_queued
        if oldest.tzinfo is None:
            return max(0.0, (now.replace(tzinfo=None) - oldest).total_seconds())
        return max(0.0, (now - oldest).total_seconds())

    return {
        "queued": depth,
        "running": running,
        "oldest_wait_seconds": wait_seconds(),
        "completed_last_minute": len(finished_rows),
        "failed_last_minute": sum(1 for status, _ in finished_rows if status != "success"),
        "median_duration_ms": durations[len(durations) // 2] if durations else None,
    }


def snapshot_storage_stats(session: Session) -> dict:
    """Snapshot volume, so growth can be watched.

    ADR 0007 keeps full content per save and defers compressing it; this is the
    number that decides when that stops being the right call.
    """
    count = int(session.exec(select(func.count(FileSnapshot.id))).one() or 0)
    total = int(
        session.exec(select(func.coalesce(func.sum(func.length(FileSnapshot.content)), 0))).one()
        or 0
    )
    return {"snapshot_count": count, "snapshot_content_bytes": total}


def get_job_for_project(session: Session, project: Project, job_id: int) -> CompileJob:
    """A job, scoped to its project.

    Returns 404 for a job belonging to someone else's project, like every other
    resource here. See docs/decisions/0003-return-404-for-another-users-resource.md.
    """
    from fastapi import status as http_status

    from src.shared.project_access import projects_exception

    job = session.get(CompileJob, job_id)
    if job is None or job.project_id != project.id:
        raise projects_exception("Compile job not found.", http_status.HTTP_404_NOT_FOUND)
    return job


def cancel_job(session: Session, job: CompileJob) -> CompileJob:
    """Cancel a queued or running compile.

    A running one is stopped by killing its container by name -- which is why the
    name is recorded on the row. The kill is best effort: if this process cannot
    reach Docker (a split deployment where the API has no socket), the row still
    reads cancelled and `compile.sh`'s own deadline remains the backstop.
    """
    import subprocess

    from fastapi import status as http_status

    from src.compiles.models import STATUS_CANCELLED
    from src.shared.project_access import projects_exception

    if job.status in TERMINAL_STATUSES:
        raise projects_exception(
            f"This compile has already finished; it is {job.status}.",
            http_status.HTTP_409_CONFLICT,
        )

    if job.status == STATUS_RUNNING and job.container_name:
        try:
            subprocess.run(  # noqa: S603 - fixed argv, name is ours
                ["docker", "kill", job.container_name],
                capture_output=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            # Logged by the caller's status; the deadline still applies.
            pass

    job.status = STATUS_CANCELLED
    job.finished_at = utc_now()
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def output_path(settings: Settings, relative: str) -> Path:
    """Resolve an output path, refusing anything outside the output directory."""
    root = Path(settings.compile_output_dir).resolve()
    resolved = (root / relative).resolve()
    if not resolved.is_relative_to(root):
        raise ProjectFilesError(f"Output path escapes the output directory: {relative!r}")
    return resolved


def _as_aware(value: "datetime") -> "datetime":
    """UTC-aware, whatever the driver handed back.

    Postgres returns aware datetimes for these columns and SQLite returns
    naive ones. Comparing the two raises, and this runs on every status poll,
    so getting it wrong means a 500 on the whole polling path.
    """
    from datetime import timezone

    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _expiry(job: CompileJob, settings: Settings) -> tuple[str, str] | None:
    """The status and reason a non-terminal job has outlived, if it has.

    None while the job is still within its allowance.
    """
    from datetime import timedelta

    from src.compiles.models import STATUS_FAILURE

    now = utc_now()

    if job.status == STATUS_QUEUED:
        # Nothing claimed it. Either every worker is busy far past what the
        # queue should hold, or none is running at all -- and from here those
        # are indistinguishable, so the message has to cover both.
        if _as_aware(job.created_at) < now - timedelta(seconds=settings.compile_queue_timeout_seconds):
            return (
                STATUS_FAILURE,
                "No compile worker picked this up. The build service may be down; "
                "try again shortly.",
            )
        return None

    if job.status == STATUS_RUNNING:
        # compile.sh enforces its own wall clock inside the container, so a job
        # still running past twice that means the worker itself died.
        if job.started_at is None:
            return None
        if _as_aware(job.started_at) < now - timedelta(seconds=settings.compile_timeout_seconds * 2):
            # Failure, not timeout. compile.sh enforces the real wall clock and
            # reports STATUS_TIMEOUT itself; reaching here means the worker
            # died mid-build, and calling that "timed out" would send the user
            # off optimising a document that was never the problem.
            return (
                STATUS_FAILURE,
                "The build service stopped responding and this compile was "
                "abandoned. Nothing is wrong with your document -- try again.",
            )
        return None

    return None


def settle_job(session: Session, job: CompileJob, settings: Settings) -> CompileJob:
    """Resolve a job that can no longer finish on its own.

    Called when a job is *read*, not only from the worker loop, because the
    case that matters most is the one where no worker is running at all:
    nothing would ever reap it, the API would keep answering `queued`, and the
    user would watch a spinner for ever.
    """
    if job.status in TERMINAL_STATUSES:
        return job

    expiry = _expiry(job, settings)
    if expiry is None:
        return job

    job.status, job.failure_reason = expiry
    job.finished_at = utc_now()
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def read_log_text(path: Path, max_bytes: int) -> str:
    """A compile log, bounded.

    A runaway document can emit a log far larger than anything anyone would
    read; sending it whole exhausts the API and then the browser. Both ends
    are kept because the errors are usually early and the summary is always
    last -- it is the middle nobody needs.
    """
    size = path.stat().st_size
    if size <= max_bytes:
        return path.read_text(encoding="utf-8", errors="replace")

    half = max_bytes // 2
    with path.open("rb") as handle:
        head = handle.read(half)
        handle.seek(-half, 2)
        tail = handle.read()

    dropped = size - len(head) - len(tail)
    marker = (
        f"\n\n... {dropped:,} bytes of this log were dropped: it is "
        f"{size:,} bytes, far past the {max_bytes:,} this viewer will load ...\n\n"
    )
    return (
        head.decode("utf-8", errors="replace")
        + marker
        + tail.decode("utf-8", errors="replace")
    )


def latest_job_for_project(session: Session, project: Project) -> CompileJob | None:
    """The project's newest compile, whatever became of it."""
    return session.exec(
        select(CompileJob)
        .where(CompileJob.project_id == project.id)
        .order_by(CompileJob.id.desc())
        .limit(1)
    ).first()


def reap_stale_jobs(session: Session, settings: Settings) -> int:
    """Settle every job that has outlived its allowance.

    The worker calls this so abandoned rows do not accumulate; reads call
    `settle_job`, which resolves one job even with no worker running.
    """
    candidates = list(
        session.exec(
            select(CompileJob).where(CompileJob.status.in_([STATUS_QUEUED, STATUS_RUNNING]))
        ).all()
    )

    reaped = 0
    for job in candidates:
        expiry = _expiry(job, settings)
        if expiry is None:
            continue
        job.status, job.failure_reason = expiry
        job.finished_at = utc_now()
        session.add(job)
        reaped += 1

    if reaped:
        session.commit()
    return reaped
