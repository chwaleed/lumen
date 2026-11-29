"""Gate 2, B0: a staged create reaches a real PDF through the WORKER.

Phase 1's A1 and A2 proved `materialise_project` and not the path to it: they
called the function themselves, so the worker never passing a resolver was
invisible to them. This drives `run_job` instead, which is the only caller that
exists in production, and asserts on a PDF produced by a real container.

Marked `texlive` because it shells out to that container, so it is deselected by
default like every other test needing the 8.4 GB image. Run it with
`pytest -m texlive`.
"""
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlmodel import Session

from src.agent.models import AgentTask, TASK_AWAITING_REVIEW
from src.agent.overlay import stage_create, stage_edit
from src.agent.replacements import Replacement
from src.compiles.models import STATUS_SUCCESS
from src.compiles.service import create_job, work_dir_for_job
from src.compiles.worker import run_job
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.service import create_file_snapshot, get_latest_file_snapshot
from src.projects.models import Project

pytestmark = pytest.mark.texlive

# The PDF can only contain the chapter's words if the staged CREATE was
# materialised -- a create has no FileEntry, so it reaches the compile through
# `extra_files` and not through the resolver.
#
# Guarded by \IfFileExists because the human's compile is supposed NOT to see
# that file: a bare \input aborts pdflatex outright when the target is missing,
# which would leave the human half of this gate with no PDF to read and so no
# way to tell "the staged text is absent" from "nothing compiled at all".
DOC = r"""\documentclass{article}
\begin{document}
Hello world
\IfFileExists{chapters/staged.tex}{\input{chapters/staged}}{}
\end{document}
"""


def _pdf_text(pdf: Path) -> str:
    out = subprocess.run(["pdftotext", str(pdf), "-"], capture_output=True, text=True)
    return out.stdout


@pytest.fixture()
def project_fixture(tmp_path: Path):
    from src.auth.models import User
    from src.auth.utils import hash_password

    # Not under /tmp: a Snap-confined Docker mounts /tmp binds empty, and the
    # test would then pass against a document that never compiled.
    work_root = Path.home() / ".lumen-test" / "worker-overlay"
    if work_root.exists():
        shutil.rmtree(work_root)
    work_root.mkdir(parents=True)

    url = f"sqlite:///{(tmp_path / 'b0.db').as_posix()}"
    settings = Settings(
        database_url=url,
        compile_work_dir=str(work_root / "work"),
        compile_output_dir=str(work_root / "out"),
        compile_cache_dir=str(work_root / "cache"),
        # Snap's Docker cannot exec with no-new-privileges, and it is the host
        # that needs the compile, not the assertion.
        compile_security_opt="",
    )
    init_db(settings)
    engine = get_engine(settings)
    with Session(engine) as s:
        user = User(name="O", email="b0@example.com",
                    password_hash=hash_password("password123"))
        s.add(user); s.commit(); s.refresh(user)
        project = Project(name="P", user_id=user.id)
        s.add(project); s.commit(); s.refresh(project)
        entry = FileEntry(project_id=project.id, name="main.tex", type="file")
        s.add(entry); s.commit(); s.refresh(entry)
        create_file_snapshot(s, entry.id, DOC)
        task = AgentTask(project_id=project.id, user_id=user.id, prompt="p",
                         mode="review", status=TASK_AWAITING_REVIEW,
                         max_iterations=25, max_compiles=20, max_tokens=2_000_000)
        s.add(task); s.commit(); s.refresh(task)
        yield settings, engine, project.id, entry.id, task.id
    _engines.pop(url, None)
    engine.dispose()


def _stage(session: Session, task_id: int, project_id: int, entry_id: int) -> None:
    entry = session.get(FileEntry, entry_id)
    stage_edit(session, task_id, entry, Replacement("Hello world", "Goodbye world"))
    stage_create(
        session, task_id, project_id, "chapters/staged.tex", "Staged chapter text.\n"
    )
    session.commit()


def _pdf(settings: Settings, job) -> Path:
    assert job.pdf_path, f"no PDF: {job.status} / {job.failure_reason}"
    return Path(settings.compile_output_dir) / job.pdf_path


def test_b0_an_agent_job_typesets_its_staged_edit_and_create(project_fixture) -> None:
    settings, engine, project_id, entry_id, task_id = project_fixture
    with Session(engine) as session:
        _stage(session, task_id, project_id, entry_id)
        project = session.get(Project, project_id)
        job = create_job(session, project, agent_task_id=task_id)

        job = run_job(session, job, settings)

        assert job.status == STATUS_SUCCESS, job.failure_reason
        text = _pdf_text(_pdf(settings, job))
        assert "Goodbye world" in text
        assert "Staged chapter text." in text
        # Nothing was written to the project: that is what makes a run abortable.
        assert get_latest_file_snapshot(session, entry_id).content == DOC
        # And none of it was written where a human's compile would materialise.
        assert (work_dir_for_job(settings, job) / "chapters" / "staged.tex").exists()
        assert not (Path(settings.compile_work_dir) / str(project_id)).exists()


def test_b0_a_human_job_on_the_same_project_sees_its_own_files(
    project_fixture,
) -> None:
    """The half that matters more: the Compile button during a pending review."""
    settings, engine, project_id, entry_id, task_id = project_fixture
    with Session(engine) as session:
        _stage(session, task_id, project_id, entry_id)
        project = session.get(Project, project_id)
        job = create_job(session, project)          # agent_task_id stays NULL

        job = run_job(session, job, settings)

        assert job.status == STATUS_SUCCESS, job.failure_reason
        text = _pdf_text(_pdf(settings, job))
        assert "Hello world" in text
        assert "Goodbye" not in text
        assert "Staged chapter text." not in text
