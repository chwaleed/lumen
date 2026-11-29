"""B10: `locate(2)` against a real two-page compile.

The unit tests feed `parse_synctex` a hand-written fixture, which proves the
parser and nothing about the format pdflatex actually emits -- real SyncTeX is
gzipped, records paths the way latexmk invoked it, and splits a page across
several input files. This is the one test that reads a synctex Lumen produced.

Marked `texlive` because it shells out to a real container, so it is deselected
by default like every other test needing the TeX Live image. Run it with
`pytest -m texlive`.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlmodel import Session

from src.agent.models import AgentTask
from src.agent.tools.base import ToolContext
from src.agent.tools.locate import locate
from src.compiles.models import STATUS_SUCCESS, CompileJob
from src.compiles.service import materialise_project, work_dir_for_job
from src.compiles.worker import _collect_outputs
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.service import create_file_snapshot

pytestmark = pytest.mark.texlive

# Page 1 is main.tex's own prose; \clearpage then puts the whole of
# chapters/intro.tex on page 2, so page 2 has one unambiguous source file.
MAIN = r"""\documentclass{article}
\begin{document}
Page one prose.
\clearpage
\input{chapters/intro}
\end{document}
"""

# Four lines, so an assertion that the located lines fall inside this file is a
# real constraint rather than a tautology.
INTRO = r"""Second page opens here.

And carries on for a further line.
"""


@pytest.fixture()
def project_fixture(tmp_path: Path):
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    # Not under /tmp: a Snap-confined Docker mounts /tmp binds empty, and the
    # test would then pass against a document that never compiled.
    work_root = Path.home() / ".lumen-test" / "locate-synctex"
    if work_root.exists():
        shutil.rmtree(work_root)
    work_root.mkdir(parents=True)

    url = f"sqlite:///{(tmp_path / 'locate.db').as_posix()}"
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
        user = User(name="O", email="locate@example.com",
                    password_hash=hash_password("password123"))
        s.add(user); s.commit(); s.refresh(user)
        project = Project(name="P", user_id=user.id)
        s.add(project); s.commit(); s.refresh(project)

        main = FileEntry(project_id=project.id, name="main.tex", type="file")
        s.add(main); s.commit(); s.refresh(main)
        create_file_snapshot(s, main.id, MAIN)

        folder = FileEntry(project_id=project.id, name="chapters", type="folder")
        s.add(folder); s.commit(); s.refresh(folder)
        intro = FileEntry(project_id=project.id, name="intro.tex", type="file",
                          parent_id=folder.id)
        s.add(intro); s.commit(); s.refresh(intro)
        create_file_snapshot(s, intro.id, INTRO)

        task = AgentTask(project_id=project.id, user_id=user.id, prompt="p",
                         mode="review", max_iterations=25, max_compiles=20,
                         max_tokens=2_000_000)
        s.add(task); s.commit(); s.refresh(task)
        s.commit()
        yield settings, engine, project, task.id
    _engines.pop(url, None)
    engine.dispose()


def test_b10_locate_maps_page_two_to_the_file_that_produced_it(project_fixture) -> None:
    settings, engine, project, task_id = project_fixture

    with Session(engine) as s:
        # agent_task_id set, because that is what `locate` scopes on and what
        # moves the work directory to work/agent-<task_id>/.
        job = CompileJob(project_id=project.id, engine="pdflatex",
                         status=STATUS_SUCCESS, agent_task_id=task_id)
        s.add(job); s.commit(); s.refresh(job)

        work = work_dir_for_job(settings, job)
        materialise_project(s, project, settings, work)
        subprocess.run(
            [str(Path(settings.compile_script)), "--work", str(work),
             "--root", "main.tex", "--deadline", "120"],
            check=True, capture_output=True, timeout=300,
            env={**os.environ,
                 "LUMEN_TEX_IMAGE": settings.tex_image,
                 "LUMEN_SECOPT": settings.compile_security_opt},
        )
        # The worker's own collector, so the stored path has exactly the
        # production shape: relative to compile_output_dir, not absolute.
        produced = _collect_outputs(settings, job, work, Path("main"))
        assert "synctex" in produced, "compile produced no synctex"
        job.synctex_path = produced["synctex"]
        s.add(job); s.commit()

        ctx = ToolContext(task_id=task_id, project_id=project.id, user_id=job.id,
                          session_factory=lambda: Session(engine), settings=settings)

    got = locate(ctx, 2)

    assert got.stale is False, got.reason
    located = dict(got.positions)
    # Project-relative, with the folder intact -- never the /work path synctex
    # recorded, which the agent could not pass to read_file or edit_file.
    assert "chapters/intro.tex" in located, got.positions
    assert not any(path.startswith("/") for path in located)
    low, high = located["chapters/intro.tex"]
    assert 1 <= low <= high <= len(INTRO.splitlines())

    # Page 1 is a different answer, which is what makes the page scoping real
    # rather than "every page returns the whole document".
    assert "chapters/intro.tex" not in dict(locate(ctx, 1).positions)
