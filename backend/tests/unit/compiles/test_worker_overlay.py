"""Task 1: the compile worker materialises an agent's job through its overlay.

Phase 1 gave `materialise_project` a `content_resolver` and `extra_files` and
nothing ever passed either, so the overlay was reachable from tests and from
nowhere else. These tests pin the *path*, not the function: Phase 1's gate
tests called `materialise_project` themselves and so could not have noticed.
"""
from pathlib import Path

import pytest
from sqlmodel import Session

from src.agent.models import AgentTask, TASK_AWAITING_REVIEW
from src.agent.overlay import stage_create, stage_edit
from src.agent.replacements import Replacement
from src.compiles.service import create_job, halt_on_error_for, materialise_for_job
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.service import create_file_snapshot, get_latest_file_snapshot
from src.projects.models import Project


@pytest.fixture()
def fixture(tmp_path: Path):
    from src.auth.models import User
    from src.auth.utils import hash_password

    url = f"sqlite:///{(tmp_path / 'worker-overlay.db').as_posix()}"
    settings = Settings(
        database_url=url,
        compile_work_dir=str(tmp_path / "work-root"),
        compile_output_dir=str(tmp_path / "out"),
        compile_cache_dir=str(tmp_path / "cache"),
    )
    init_db(settings)
    engine = get_engine(settings)
    with Session(engine) as s:
        user = User(name="O", email="wo@example.com",
                    password_hash=hash_password("password123"))
        s.add(user); s.commit(); s.refresh(user)
        project = Project(name="P", user_id=user.id)
        s.add(project); s.commit(); s.refresh(project)
        entry = FileEntry(project_id=project.id, name="main.tex", type="file")
        s.add(entry); s.commit(); s.refresh(entry)
        create_file_snapshot(s, entry.id, "Hello world")
        task = AgentTask(project_id=project.id, user_id=user.id, prompt="p",
                         mode="review", status=TASK_AWAITING_REVIEW,
                         max_iterations=25, max_compiles=20, max_tokens=2_000_000)
        s.add(task); s.commit(); s.refresh(task)
        yield settings, engine, project.id, entry.id, task.id
    _engines.pop(url, None)
    engine.dispose()


def test_an_agent_job_materialises_through_the_overlay(tmp_path, fixture) -> None:
    """The worker, not materialise_project, is what has to pass the resolver."""
    settings, engine, project_id, entry_id, task_id = fixture
    with Session(engine) as session:
        entry = session.get(FileEntry, entry_id)
        stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
        stage_create(session, task_id, project_id, "chapters/new.tex", "New chapter.")
        project = session.get(Project, project_id)
        job = create_job(session, project, agent_task_id=task_id)

        work = tmp_path / "work"
        written = materialise_for_job(session, job, project, settings, work)

        assert (work / "main.tex").read_text() == "Goodbye world"
        assert (work / "chapters" / "new.tex").read_text() == "New chapter."
        assert "chapters/new.tex" in written
        # The project itself is untouched: that is the whole point of staging.
        assert get_latest_file_snapshot(session, entry_id).content == "Hello world"


def test_a_human_job_is_unaffected(tmp_path, fixture) -> None:
    settings, engine, project_id, entry_id, task_id = fixture
    with Session(engine) as session:
        entry = session.get(FileEntry, entry_id)
        stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
        stage_create(session, task_id, project_id, "chapters/new.tex", "New chapter.")
        project = session.get(Project, project_id)
        job = create_job(session, project)          # agent_task_id stays NULL

        work = tmp_path / "work"
        materialise_for_job(session, job, project, settings, work)

        # A staged edit must leak into nobody else's compile, including the
        # user's own Compile button on the same project.
        assert (work / "main.tex").read_text() == "Hello world"
        assert not (work / "chapters" / "new.tex").exists()


def test_halt_on_error_is_requested_only_for_agent_jobs(fixture) -> None:
    settings, engine, project_id, _, task_id = fixture
    with Session(engine) as session:
        project = session.get(Project, project_id)
        agent_job = create_job(session, project, agent_task_id=task_id)
        human_job = create_job(session, project)
        assert halt_on_error_for(agent_job) is True
        assert halt_on_error_for(human_job) is False


class TestRunJobTakesThatPath:
    """The helpers existing is not the same as the worker calling them.

    That gap is this task: `materialise_for_job` and `halt_on_error_for` could
    both be correct and `run_job` still typeset the project without the staged
    edits, which is exactly what Phase 1 shipped.
    """

    @staticmethod
    def _run(monkeypatch, session, job, settings) -> list[str]:
        """Run the worker with the container stubbed, and return its argv."""
        import subprocess

        from src.compiles import worker

        captured: list[str] = []

        def fake_run(argv, **kwargs):
            captured.extend(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(worker.subprocess, "run", fake_run)
        worker.run_job(session, job, settings)
        return captured

    def test_an_agent_job_gets_the_overlay_and_the_flag(
        self, monkeypatch, fixture
    ) -> None:
        settings, engine, project_id, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            stage_create(session, task_id, project_id, "chapters/new.tex", "New.")
            session.commit()
            project = session.get(Project, project_id)
            job = create_job(session, project, agent_task_id=task_id)

            argv = self._run(monkeypatch, session, job, settings)

            work = Path(settings.compile_work_dir) / str(project_id)
            assert (work / "main.tex").read_text() == "Goodbye world"
            assert (work / "chapters" / "new.tex").read_text() == "New."
            assert "--halt-on-error" in argv

    def test_a_human_job_gets_neither(self, monkeypatch, fixture) -> None:
        settings, engine, project_id, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            stage_create(session, task_id, project_id, "chapters/new.tex", "New.")
            session.commit()
            project = session.get(Project, project_id)
            job = create_job(session, project)

            argv = self._run(monkeypatch, session, job, settings)

            work = Path(settings.compile_work_dir) / str(project_id)
            assert (work / "main.tex").read_text() == "Hello world"
            assert not (work / "chapters" / "new.tex").exists()
            assert "--halt-on-error" not in argv
