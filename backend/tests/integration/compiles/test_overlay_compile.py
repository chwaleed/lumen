"""Gate 1, A1 and A2: staged edits reach the PDF, and leak nowhere else.

This is the acceptance test for Phase 1 as a whole. Everything else in this
phase is a unit test; this is the one that proves the pieces compose -- an
overlay row, a resolver, a real compile, and a PDF whose text came from an edit
that is not in the project.

Marked `texlive` because it shells out to a real container, so it is deselected
by default like every other test needing the 8.4 GB image. Run it with
`pytest -m texlive`.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlmodel import Session

from src.agent.models import AgentTask
from src.agent.overlay import overlay_resolver, stage_edit
from src.agent.replacements import Replacement
from src.compiles.service import materialise_project
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.service import create_file_snapshot, get_latest_file_snapshot

pytestmark = pytest.mark.texlive

DOC = r"""\documentclass{article}
\begin{document}
Hello world
\end{document}
"""


def _pdf_text(pdf: Path) -> str:
    out = subprocess.run(["pdftotext", str(pdf), "-"], capture_output=True, text=True)
    return out.stdout


@pytest.fixture()
def project_fixture(tmp_path: Path):
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    # Not under /tmp: a Snap-confined Docker mounts /tmp binds empty, and the
    # test would then pass against a document that never compiled.
    work_root = Path.home() / ".lumen-test" / "overlay-compile"
    if work_root.exists():
        shutil.rmtree(work_root)
    work_root.mkdir(parents=True)

    url = f"sqlite:///{(tmp_path / 'e2e.db').as_posix()}"
    settings = Settings(
        database_url=url,
        compile_work_dir=str(work_root / "work"),
        compile_output_dir=str(work_root / "out"),
        compile_cache_dir=str(work_root / "cache"),
        # Same reason the uploaded-asset integration test drops it: Snap's
        # Docker cannot exec with no-new-privileges, and it is the host that
        # needs the compile, not the assertion.
        compile_security_opt="",
    )
    init_db(settings)
    engine = get_engine(settings)
    with Session(engine) as s:
        user = User(name="O", email="e2e@example.com",
                    password_hash=hash_password("password123"))
        s.add(user); s.commit(); s.refresh(user)
        project = Project(name="P", user_id=user.id)
        s.add(project); s.commit(); s.refresh(project)
        entry = FileEntry(project_id=project.id, name="main.tex", type="file")
        s.add(entry); s.commit(); s.refresh(entry)
        create_file_snapshot(s, entry.id, DOC)
        task = AgentTask(project_id=project.id, user_id=user.id, prompt="p",
                         mode="review", max_iterations=25, max_compiles=20,
                         max_tokens=2_000_000)
        s.add(task); s.commit(); s.refresh(task)
        yield settings, engine, project, entry.id, task.id
    _engines.pop(url, None)
    engine.dispose()


def _compile(settings: Settings, work_dir: Path) -> Path:
    script = Path(settings.compile_script)
    subprocess.run(
        [str(script), "--work", str(work_dir), "--root", "main.tex", "--deadline", "120"],
        check=True, capture_output=True, timeout=300,
        # compile.sh reads the image and the security option from the
        # environment, so a Settings that configures them has to be passed
        # through the same way the worker passes it.
        env={
            **os.environ,
            "LUMEN_TEX_IMAGE": settings.tex_image,
            "LUMEN_SECOPT": settings.compile_security_opt,
        },
    )
    return work_dir / "main.pdf"


def test_a1_staged_edits_reach_the_pdf_without_touching_the_project(
    project_fixture,
) -> None:
    settings, engine, project, entry_id, task_id = project_fixture
    with Session(engine) as s:
        entry = s.get(FileEntry, entry_id)
        stage_edit(s, task_id, entry, Replacement("Hello world", "Goodbye world"))
        s.commit()

        work = Path(settings.compile_work_dir) / f"agent-{task_id}"
        materialise_project(
            s, project, settings, work,
            content_resolver=overlay_resolver(s, task_id),
        )
        pdf = _compile(settings, work)

        assert "Goodbye world" in _pdf_text(pdf)
        # The project itself never moved.
        assert get_latest_file_snapshot(s, entry_id).content == DOC


def test_a2_a_compile_outside_the_task_is_unaffected(project_fixture) -> None:
    settings, engine, project, entry_id, task_id = project_fixture
    with Session(engine) as s:
        entry = s.get(FileEntry, entry_id)
        stage_edit(s, task_id, entry, Replacement("Hello world", "Goodbye world"))
        s.commit()

        work = Path(settings.compile_work_dir) / str(project.id)
        materialise_project(s, project, settings, work)
        pdf = _compile(settings, work)

        text = _pdf_text(pdf)
        assert "Hello world" in text
        assert "Goodbye" not in text
