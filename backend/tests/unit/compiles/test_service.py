from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlmodel import Session, SQLModel

from src.agent.models import TASK_QUEUED, AgentTask
from src.auth.models import User
from src.compiles import models as _compile_models  # noqa: F401
from src.compiles.models import STATUS_QUEUED, STATUS_RUNNING, CompileJob
from src.compiles.service import (
    ProjectFilesError,
    claim_next_job,
    create_job,
    ensure_project_fits,
    materialise_project,
    project_size_bytes,
    project_source_paths,
    queue_stats,
    reap_stale_jobs,
    resolve_root_tex,
    running_jobs_per_user,
    running_jobs_per_user_split,
)
from src.core.config import Settings
from src.core.security import utc_now
from src.db.session import _engines, get_engine
from src.file_entries.models import FileEntry
from src.file_snapshots.models import FileSnapshot
from src.projects.models import Project


def _project_with_file(session: Session, name: str, content: str):
    """A one-file project whose single file has one snapshot."""
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.file_entries.models import FileEntry
    from src.file_snapshots.service import create_file_snapshot
    from src.projects.models import Project

    user = User(name="O", email=f"{name}@example.com",
                password_hash=hash_password("password123"))
    session.add(user)
    session.commit()
    session.refresh(user)

    project = Project(name="P", user_id=user.id)
    session.add(project)
    session.commit()
    session.refresh(project)

    entry = FileEntry(project_id=project.id, name=name, type="file")
    session.add(entry)
    session.commit()
    session.refresh(entry)

    create_file_snapshot(session, entry.id, content)
    session.commit()
    return project, entry


@pytest.fixture()
def compile_session(tmp_path: Path):
    database_url = f"sqlite:///{(tmp_path / 'compiles.db').as_posix()}"
    _engines.pop(database_url, None)
    engine = get_engine(Settings(database_url=database_url))
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    _engines.pop(database_url, None)


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url="sqlite:///:memory:",
        compile_work_dir=str(tmp_path / "work"),
        compile_output_dir=str(tmp_path / "out"),
    )


def _project(session: Session, engine: str = "pdflatex") -> Project:
    user = User(email=f"u{utc_now().timestamp()}@example.com", password_hash="x", name="U")
    session.add(user)
    session.commit()
    session.refresh(user)
    project = Project(name="P", user_id=user.id, engine=engine)
    session.add(project)
    session.commit()
    session.refresh(project)
    return project


def _file(session: Session, project: Project, name: str, content: str, parent_id=None) -> FileEntry:
    entry = FileEntry(project_id=project.id, parent_id=parent_id, name=name, type="file")
    session.add(entry)
    session.commit()
    session.refresh(entry)
    session.add(FileSnapshot(file_id=entry.id, content=content, version=1))
    session.commit()
    return entry


def _folder(session: Session, project: Project, name: str, parent_id=None) -> FileEntry:
    entry = FileEntry(project_id=project.id, parent_id=parent_id, name=name, type="folder")
    session.add(entry)
    session.commit()
    session.refresh(entry)
    return entry


class TestProjectSourcePaths:
    def test_nested_folders_become_relative_paths(self, compile_session: Session) -> None:
        project = _project(compile_session)
        _file(compile_session, project, "main.tex", "x")
        chapters = _folder(compile_session, project, "chapters")
        one = _folder(compile_session, project, "one", chapters.id)
        _file(compile_session, project, "intro.tex", "y", one.id)

        paths = {path for _, path in project_source_paths(compile_session, project)}
        assert paths == {"main.tex", "chapters/one/intro.tex"}

    def test_folders_are_not_materialised_as_files(self, compile_session: Session) -> None:
        project = _project(compile_session)
        _folder(compile_session, project, "empty")
        assert project_source_paths(compile_session, project) == []

    @pytest.mark.parametrize("name", ["..", "../escape.tex", "a/b.tex", "", "x\\y.tex"])
    def test_names_that_could_escape_the_work_dir_are_rejected(
        self, compile_session: Session, name: str
    ) -> None:
        # Materialising writes user-supplied names to disk, so this is a trust
        # boundary: reject rather than sanitise.
        project = _project(compile_session)
        _file(compile_session, project, name, "x")
        with pytest.raises(ProjectFilesError):
            project_source_paths(compile_session, project)


class TestResolveRootTex:
    def test_prefers_main_tex(self) -> None:
        assert resolve_root_tex(["a.tex", "main.tex", "z.tex"]) == "main.tex"

    def test_prefers_shallowest_when_no_main(self) -> None:
        assert resolve_root_tex(["deep/one/a.tex", "b.tex"]) == "b.tex"

    def test_honours_an_explicit_root(self) -> None:
        assert resolve_root_tex(["main.tex", "thesis.tex"], "thesis.tex") == "thesis.tex"

    def test_ignores_an_explicit_root_that_is_not_present(self) -> None:
        assert resolve_root_tex(["main.tex"], "gone.tex") == "main.tex"

    def test_raises_without_any_tex(self) -> None:
        with pytest.raises(ProjectFilesError):
            resolve_root_tex(["refs.bib", "logo.png"])


class TestMaterialise:
    def test_writes_files_and_nested_folders(
        self, compile_session: Session, settings: Settings
    ) -> None:
        project = _project(compile_session)
        _file(compile_session, project, "main.tex", "root")
        sections = _folder(compile_session, project, "sections")
        _file(compile_session, project, "intro.tex", "intro body", sections.id)

        work = Path(settings.compile_work_dir) / "1"
        written = materialise_project(compile_session, project, settings, work)

        assert sorted(written) == ["main.tex", "sections/intro.tex"]
        assert (work / "main.tex").read_text() == "root"
        assert (work / "sections" / "intro.tex").read_text() == "intro body"

    def test_latexmk_artifacts_survive_a_second_materialise(
        self, compile_session: Session, settings: Settings
    ) -> None:
        # The ~7s warm rebuild depends on this; see ADR 0010.
        project = _project(compile_session)
        _file(compile_session, project, "main.tex", "root")
        work = Path(settings.compile_work_dir) / "1"
        materialise_project(compile_session, project, settings, work)
        (work / "main.aux").write_text("aux state")

        materialise_project(compile_session, project, settings, work)
        assert (work / "main.aux").read_text() == "aux state"

    def test_a_deleted_file_is_pruned_on_the_next_materialise(
        self, compile_session: Session, settings: Settings
    ) -> None:
        project = _project(compile_session)
        _file(compile_session, project, "main.tex", "root")
        gone = _file(compile_session, project, "old.tex", "stale")
        work = Path(settings.compile_work_dir) / "1"
        materialise_project(compile_session, project, settings, work)
        assert (work / "old.tex").exists()

        compile_session.delete(gone)
        compile_session.commit()
        materialise_project(compile_session, project, settings, work)

        assert not (work / "old.tex").exists()
        assert (work / "main.tex").exists()


class TestMaterialiseContentResolver:
    """The agent compiles its staged edits without `compiles` knowing about it.

    An injected callable rather than a query into the agent's overlay: `compiles`
    is the older module and must not depend on the newer one.
    """

    @pytest.fixture()
    def settings(self, tmp_path: Path) -> Settings:
        """Overrides the module-level `settings` fixture above.

        That fixture points at `sqlite:///:memory:`, which is fine for
        `compile_session` (its own engine, created with `create_all`) but not for
        `session` (from conftest): that fixture runs migrations through a
        *different* engine than the one it then queries, so an in-memory
        database never sees its own tables. `_project_with_file` needs real
        migrated tables (users, projects, ...), so this gives it a file-backed
        database under tmp_path -- the same shape conftest's own fixture uses.
        """
        database_url = f"sqlite:///{(tmp_path / 'resolver.db').as_posix()}"
        return Settings(
            database_url=database_url,
            compile_work_dir=str(tmp_path / "work"),
            compile_output_dir=str(tmp_path / "out"),
            s3_bucket_name="test-bucket",
            s3_region="us-east-1",
        )

    def test_resolver_content_is_written_instead_of_the_snapshot(
        self, session: Session, settings: Settings
    ) -> None:
        project, entry = _project_with_file(session, "main.tex", "from snapshot")
        work = Path(settings.compile_work_dir) / "resolver-1"

        materialise_project(
            session, project, settings, work,
            content_resolver=lambda e: "from resolver",
        )

        assert (work / "main.tex").read_text(encoding="utf-8") == "from resolver"

    def test_returning_none_falls_back_to_the_snapshot(
        self, session: Session, settings: Settings
    ) -> None:
        project, entry = _project_with_file(session, "main.tex", "from snapshot")
        work = Path(settings.compile_work_dir) / "resolver-2"

        materialise_project(
            session, project, settings, work, content_resolver=lambda e: None
        )

        assert (work / "main.tex").read_text(encoding="utf-8") == "from snapshot"

    def test_omitting_the_resolver_is_unchanged_behaviour(
        self, session: Session, settings: Settings
    ) -> None:
        project, entry = _project_with_file(session, "main.tex", "from snapshot")
        work = Path(settings.compile_work_dir) / "resolver-3"

        materialise_project(session, project, settings, work)

        assert (work / "main.tex").read_text(encoding="utf-8") == "from snapshot"

    def test_an_empty_string_from_the_resolver_is_not_none(
        self, session: Session, settings: Settings
    ) -> None:
        # The contract is `is None`, not falsiness: an agent that empties a file
        # has an opinion, and treating "" as "no opinion" would silently
        # resurrect the snapshot it just cleared.
        project, entry = _project_with_file(session, "main.tex", "from snapshot")
        work = Path(settings.compile_work_dir) / "resolver-5"

        materialise_project(
            session, project, settings, work, content_resolver=lambda e: ""
        )

        assert (work / "main.tex").read_text(encoding="utf-8") == ""

    def test_extra_files_are_written_for_paths_with_no_entry(
        self, session: Session, settings: Settings
    ) -> None:
        project, entry = _project_with_file(session, "main.tex", "from snapshot")
        work = Path(settings.compile_work_dir) / "resolver-6"

        written = materialise_project(
            session, project, settings, work,
            extra_files={"chapters/new.tex": "staged create"},
        )

        assert (work / "chapters" / "new.tex").read_text(encoding="utf-8") == "staged create"
        # In the manifest, so a later compile without the create prunes it.
        assert "chapters/new.tex" in written

    def test_an_extra_file_never_overwrites_a_real_project_file(
        self, session: Session, settings: Settings
    ) -> None:
        project, entry = _project_with_file(session, "main.tex", "from snapshot")
        work = Path(settings.compile_work_dir) / "resolver-7"

        materialise_project(
            session, project, settings, work,
            extra_files={"main.tex": "from an extra file"},
        )

        assert (work / "main.tex").read_text(encoding="utf-8") == "from snapshot"

    def test_an_unsafe_extra_path_is_refused(
        self, session: Session, settings: Settings
    ) -> None:
        project, entry = _project_with_file(session, "main.tex", "from snapshot")
        work = Path(settings.compile_work_dir) / "resolver-8"

        with pytest.raises(ProjectFilesError):
            materialise_project(
                session, project, settings, work,
                extra_files={"../escape.tex": "out of the work directory"},
            )

    def test_the_rewrite_only_if_changed_check_survives(
        self, session: Session, settings: Settings
    ) -> None:
        # An unchanged mtime is what stops latexmk redoing finished work, so the
        # resolver must not defeat it.
        project, entry = _project_with_file(session, "main.tex", "same")
        work = Path(settings.compile_work_dir) / "resolver-4"
        materialise_project(session, project, settings, work,
                            content_resolver=lambda e: "same")
        first_mtime = (work / "main.tex").stat().st_mtime_ns

        materialise_project(session, project, settings, work,
                            content_resolver=lambda e: "same")

        assert (work / "main.tex").stat().st_mtime_ns == first_mtime


class TestQueue:
    def test_claim_takes_the_oldest_queued_job_and_marks_it_running(
        self, compile_session: Session
    ) -> None:
        project = _project(compile_session)
        first = create_job(compile_session, project)
        create_job(compile_session, project)

        claimed = claim_next_job(compile_session)
        assert claimed is not None
        assert claimed.id == first.id
        assert claimed.status == STATUS_RUNNING
        assert claimed.started_at is not None

    def test_claim_returns_none_when_the_queue_is_empty(self, compile_session: Session) -> None:
        assert claim_next_job(compile_session) is None

    def test_a_claimed_job_is_not_claimed_twice(self, compile_session: Session) -> None:
        project = _project(compile_session)
        create_job(compile_session, project)
        assert claim_next_job(compile_session) is not None
        assert claim_next_job(compile_session) is None

    def test_job_snapshots_the_project_engine(self, compile_session: Session) -> None:
        project = _project(compile_session, engine="xelatex")
        job = create_job(compile_session, project)
        assert job.engine == "xelatex"
        assert job.status == STATUS_QUEUED

    def test_reap_fails_a_job_whose_worker_died(self, compile_session: Session) -> None:
        from datetime import timedelta

        project = _project(compile_session)
        job = create_job(compile_session, project)
        job.status = STATUS_RUNNING
        job.started_at = utc_now() - timedelta(seconds=1000)
        compile_session.add(job)
        compile_session.commit()

        assert reap_stale_jobs(compile_session, _settings(timeout_seconds=60)) == 1
        compile_session.refresh(job)
        assert job.status == "failure"
        assert job.finished_at is not None

    def test_reap_leaves_a_job_still_within_its_deadline(self, compile_session: Session) -> None:
        project = _project(compile_session)
        job = create_job(compile_session, project)
        job.status = STATUS_RUNNING
        job.started_at = utc_now()
        compile_session.add(job)
        compile_session.commit()

        assert reap_stale_jobs(compile_session, _settings(timeout_seconds=300)) == 0
        compile_session.refresh(job)
        assert job.status == STATUS_RUNNING


def _settings(*, timeout_seconds: int, queue_seconds: int = 10_000) -> Settings:
    """Settings for the reaper; the queue deadline defaults to never firing."""
    return Settings(
        database_url="sqlite:///:memory:",
        compile_timeout_seconds=timeout_seconds,
        compile_queue_timeout_seconds=queue_seconds,
    )


class TestReadLogText:
    """A log has to be bounded before it reaches memory, then a browser."""

    def test_a_small_log_is_returned_whole(self, tmp_path: Path) -> None:
        from src.compiles.service import read_log_text

        log = tmp_path / "small.log"
        log.write_text("every line matters\n" * 10)

        assert read_log_text(log, 1_000_000) == log.read_text()

    def test_a_huge_log_keeps_both_ends(self, tmp_path: Path) -> None:
        # M0 produced a 186 MB log from a runaway document. Sending that whole
        # exhausts the API and then kills the tab it is sent to.
        from src.compiles.service import read_log_text

        log = tmp_path / "huge.log"
        log.write_text("START-MARKER\n" + ("filler\n" * 200_000) + "END-MARKER\n")

        text = read_log_text(log, 4096)

        assert len(text) < 10_000
        assert "START-MARKER" in text
        assert "END-MARKER" in text
        # And it says so, rather than silently serving a truncated log.
        assert "were dropped" in text

    def test_invalid_utf8_does_not_raise(self, tmp_path: Path) -> None:
        # Fonts and encodings put arbitrary bytes in a TeX log.
        from src.compiles.service import read_log_text

        log = tmp_path / "bytes.log"
        log.write_bytes(b"ok \xff\xfe bad bytes\n" + b"x" * 9000)

        assert "ok" in read_log_text(log, 4096)


class TestSettleJob:
    """A polled job must always reach a terminal state.

    The worker is the only thing that reaps, so with no worker running a job
    stayed `queued` for ever and the UI span a spinner indefinitely.
    """

    def test_an_unclaimed_job_is_failed_with_a_reason(self, compile_session: Session) -> None:
        from src.compiles.service import settle_job

        project = _project(compile_session)
        job = create_job(compile_session, project)
        job.created_at = utc_now() - timedelta(seconds=600)
        compile_session.add(job)
        compile_session.commit()

        settled = settle_job(
            compile_session, job, _settings(timeout_seconds=300, queue_seconds=120)
        )

        assert settled.status == "failure"
        assert "worker" in settled.failure_reason
        assert settled.finished_at is not None

    def test_a_freshly_queued_job_is_left_alone(self, compile_session: Session) -> None:
        from src.compiles.service import settle_job

        project = _project(compile_session)
        job = create_job(compile_session, project)

        settled = settle_job(
            compile_session, job, _settings(timeout_seconds=300, queue_seconds=120)
        )

        assert settled.status == STATUS_QUEUED

    def test_a_job_whose_worker_died_is_failed_not_timed_out(
        self, compile_session: Session
    ) -> None:
        # "Timed out" would send the user optimising a document that was fine.
        from src.compiles.service import settle_job

        project = _project(compile_session)
        job = create_job(compile_session, project)
        job.status = STATUS_RUNNING
        job.started_at = utc_now() - timedelta(seconds=5000)
        compile_session.add(job)
        compile_session.commit()

        settled = settle_job(compile_session, job, _settings(timeout_seconds=300))

        assert settled.status == "failure"
        assert "stopped responding" in settled.failure_reason

    def test_a_finished_job_is_never_rewritten(self, compile_session: Session) -> None:
        from src.compiles.models import STATUS_SUCCESS
        from src.compiles.service import settle_job

        project = _project(compile_session)
        job = create_job(compile_session, project)
        job.status = STATUS_SUCCESS
        job.created_at = utc_now() - timedelta(seconds=99_999)
        compile_session.add(job)
        compile_session.commit()

        settled = settle_job(compile_session, job, _settings(timeout_seconds=1))

        assert settled.status == STATUS_SUCCESS
        assert settled.failure_reason is None

    def test_naive_timestamps_do_not_crash_the_poll_path(
        self, compile_session: Session
    ) -> None:
        # SQLite hands back naive datetimes where Postgres hands back aware
        # ones. Comparing the two raises, and this runs on every status poll.
        from src.compiles.service import settle_job

        project = _project(compile_session)
        job = create_job(compile_session, project)
        job.created_at = datetime(2020, 1, 1)  # naive, as SQLite would return
        compile_session.add(job)
        compile_session.commit()

        settled = settle_job(compile_session, job, _settings(timeout_seconds=300))

        assert settled.status == "failure"


def _project_for(session: Session, user: User, name: str = "P") -> Project:
    project = Project(name=name, user_id=user.id, engine="pdflatex")
    session.add(project)
    session.commit()
    session.refresh(project)
    return project


def _user(session: Session, email: str) -> User:
    user = User(email=email, password_hash="x", name="U")
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


class TestPerUserConcurrency:
    def test_a_user_at_their_limit_is_skipped_for_someone_waiting(
        self, compile_session: Session
    ) -> None:
        # Fair use, not a paywall: one account must not starve the fleet.
        settings = Settings(database_url="sqlite:///:memory:", compile_max_concurrent_per_user=1)
        greedy = _user(compile_session, "greedy@example.com")
        polite = _user(compile_session, "polite@example.com")
        greedy_project = _project_for(compile_session, greedy, "greedy")
        polite_project = _project_for(compile_session, polite, "polite")

        first = create_job(compile_session, greedy_project)
        second = create_job(compile_session, greedy_project)
        third = create_job(compile_session, polite_project)

        claimed_first = claim_next_job(compile_session, settings)
        assert claimed_first.id == first.id

        # The greedy user's second job is older than the polite user's, but they
        # are already at their limit, so the polite one runs.
        claimed_second = claim_next_job(compile_session, settings)
        assert claimed_second.id == third.id
        assert second.id not in {claimed_first.id, claimed_second.id}

    def test_nothing_is_claimed_when_every_owner_is_at_their_limit(
        self, compile_session: Session
    ) -> None:
        settings = Settings(database_url="sqlite:///:memory:", compile_max_concurrent_per_user=1)
        user = _user(compile_session, "solo@example.com")
        project = _project_for(compile_session, user)
        create_job(compile_session, project)
        create_job(compile_session, project)

        assert claim_next_job(compile_session, settings) is not None
        # Queued, not starved: the next tick will pick it up.
        assert claim_next_job(compile_session, settings) is None

    def test_running_jobs_are_counted_per_user(self, compile_session: Session) -> None:
        settings = Settings(database_url="sqlite:///:memory:", compile_max_concurrent_per_user=5)
        user = _user(compile_session, "counted@example.com")
        project = _project_for(compile_session, user)
        create_job(compile_session, project)
        create_job(compile_session, project)
        claim_next_job(compile_session, settings)
        claim_next_job(compile_session, settings)

        assert running_jobs_per_user(compile_session) == {user.id: 2}


def _agent_task(session: Session, project: Project, user: User) -> AgentTask:
    task = AgentTask(project_id=project.id, user_id=user.id, prompt="p", mode="review",
                     status=TASK_QUEUED, max_iterations=25, max_compiles=20,
                     max_tokens=2_000_000)
    session.add(task)
    session.commit()
    session.refresh(task)
    return task


def _insert_jobs(session: Session, project: Project, status: str, *,
                 count: int = 1, agent_task_id: int | None = None) -> list[int]:
    """Jobs in `status`, inserted rather than claimed: claiming is under test."""
    ids = []
    for _ in range(count):
        job = CompileJob(project_id=project.id, engine="pdflatex", status=status,
                         agent_task_id=agent_task_id)
        session.add(job)
        session.commit()
        session.refresh(job)
        ids.append(job.id)
    return ids


class TestClaimPartition:
    """Agent compiles get their own slot, so neither kind starves the other."""

    def test_an_agent_job_is_claimable_while_the_user_is_at_the_interactive_limit(
        self, compile_session: Session
    ) -> None:
        settings = Settings(database_url="sqlite:///:memory:")
        user = _user(compile_session, "atlimit@example.com")
        project = _project_for(compile_session, user)
        task = _agent_task(compile_session, project, user)
        # Two interactive running is the whole interactive allowance. An agent
        # job must still claim, or watching the agent work and pressing Compile
        # block each other.
        _insert_jobs(compile_session, project, STATUS_RUNNING, count=2)
        agent_job = _insert_jobs(
            compile_session, project, STATUS_QUEUED, agent_task_id=task.id)[0]

        claimed = claim_next_job(compile_session, settings)

        assert claimed is not None
        assert claimed.id == agent_job

    def test_a_second_agent_job_waits_while_an_interactive_one_claims(
        self, compile_session: Session
    ) -> None:
        settings = Settings(database_url="sqlite:///:memory:")
        user = _user(compile_session, "agentbusy@example.com")
        project = _project_for(compile_session, user)
        task = _agent_task(compile_session, project, user)
        _insert_jobs(compile_session, project, STATUS_RUNNING, agent_task_id=task.id)
        # Queued first, so an unpartitioned claim -- which sees one job in
        # flight and a limit of two -- would take this one.
        _insert_jobs(compile_session, project, STATUS_QUEUED, agent_task_id=task.id)
        interactive = _insert_jobs(compile_session, project, STATUS_QUEUED)[0]

        claimed = claim_next_job(compile_session, settings)

        # The agent is at its limit of one; the user is nowhere near theirs.
        assert claimed is not None
        assert claimed.id == interactive

    def test_nothing_is_claimed_when_both_partitions_are_full(
        self, compile_session: Session
    ) -> None:
        settings = Settings(database_url="sqlite:///:memory:")
        user = _user(compile_session, "bothfull@example.com")
        project = _project_for(compile_session, user)
        task = _agent_task(compile_session, project, user)
        _insert_jobs(compile_session, project, STATUS_RUNNING, count=2)
        _insert_jobs(compile_session, project, STATUS_RUNNING, agent_task_id=task.id)
        _insert_jobs(compile_session, project, STATUS_QUEUED)
        _insert_jobs(compile_session, project, STATUS_QUEUED, agent_task_id=task.id)

        # Three is the ceiling, not two: 2 interactive plus 1 agent.
        assert claim_next_job(compile_session, settings) is None

    def test_running_jobs_per_user_still_returns_a_total(
        self, compile_session: Session
    ) -> None:
        user = _user(compile_session, "split@example.com")
        project = _project_for(compile_session, user)
        task = _agent_task(compile_session, project, user)
        _insert_jobs(compile_session, project, STATUS_RUNNING)
        _insert_jobs(compile_session, project, STATUS_RUNNING, agent_task_id=task.id)

        # The wrapper keeps existing consumers working.
        assert running_jobs_per_user(compile_session)[user.id] == 2
        assert running_jobs_per_user_split(compile_session)[user.id] == (1, 1)


class TestProjectSize:
    def test_counts_uploaded_bytes_and_live_text(self, compile_session: Session) -> None:
        project = _project(compile_session)
        _file(compile_session, project, "main.tex", "x" * 100)
        upload = FileEntry(
            project_id=project.id,
            parent_id=None,
            name="figure.png",
            type="file",
            file_url="https://example.com/figure.png",
            size_bytes=500,
        )
        compile_session.add(upload)
        compile_session.commit()

        assert project_size_bytes(compile_session, project.id) == 600

    def test_only_the_newest_snapshot_of_a_file_counts(self, compile_session: Session) -> None:
        # The history is append-only and never written to disk, so counting it
        # would reject projects that are not actually large.
        project = _project(compile_session)
        entry = _file(compile_session, project, "main.tex", "x" * 10)
        compile_session.add(FileSnapshot(file_id=entry.id, content="y" * 40, version=2))
        compile_session.commit()

        assert project_size_bytes(compile_session, project.id) == 40

    def test_submit_is_refused_when_the_project_is_too_large(
        self, compile_session: Session
    ) -> None:
        from fastapi import HTTPException

        project = _project(compile_session)
        _file(compile_session, project, "main.tex", "x" * 5000)
        settings = Settings(database_url="sqlite:///:memory:", compile_max_project_bytes=1000)

        with pytest.raises(HTTPException) as error:
            ensure_project_fits(compile_session, project.id, settings)

        assert error.value.status_code == 413

    def test_a_normal_project_passes(self, compile_session: Session) -> None:
        project = _project(compile_session)
        _file(compile_session, project, "main.tex", "a thesis chapter")
        ensure_project_fits(
            compile_session, project.id, Settings(database_url="sqlite:///:memory:")
        )


class TestQueueStats:
    def test_reports_depth_and_running(self, compile_session: Session) -> None:
        settings = Settings(database_url="sqlite:///:memory:")
        project = _project(compile_session)
        create_job(compile_session, project)
        create_job(compile_session, project)
        claim_next_job(compile_session, settings)

        stats = queue_stats(compile_session)

        assert stats["queued"] == 1
        assert stats["running"] == 1
        assert stats["oldest_wait_seconds"] is not None

    def test_an_empty_queue_reports_no_wait(self, compile_session: Session) -> None:
        stats = queue_stats(compile_session)

        assert stats["queued"] == 0
        assert stats["oldest_wait_seconds"] is None
        assert stats["median_duration_ms"] is None
