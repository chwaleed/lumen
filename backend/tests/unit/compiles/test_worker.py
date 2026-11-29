from pathlib import Path

import pytest
from sqlmodel import Session, SQLModel

from src.auth.models import User
from src.compiles import models as _compile_models  # noqa: F401
from src.compiles.models import CompileJob
from src.compiles.service import work_dir_for_job
from src.compiles.worker import _cache_dir, _count_errors, _finish
from src.core.config import Settings
from src.db.session import _engines, get_engine
from src.file_entries import models as _file_entry_models  # noqa: F401
from src.file_snapshots import models as _file_snapshot_models  # noqa: F401
from src.projects.models import Project


@pytest.fixture()
def compile_session(tmp_path: Path):
    database_url = f"sqlite:///{(tmp_path / 'worker.db').as_posix()}"
    _engines.pop(database_url, None)
    engine = get_engine(Settings(database_url=database_url))
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    _engines.pop(database_url, None)


def _make_project(session: Session) -> Project:
    user = User(email="worker@example.com", password_hash="x", name="U")
    session.add(user)
    session.commit()
    session.refresh(user)
    project = Project(name="P", user_id=user.id, engine="pdflatex")
    session.add(project)
    session.commit()
    session.refresh(project)
    return project


class TestCountErrors:
    def test_counts_file_line_errors(self) -> None:
        log = "./main.tex:4: Missing $ inserted.\n./sections/bad.tex:1: Undefined control sequence.\n"
        assert _count_errors(log) == 2

    def test_counts_errors_with_no_location(self) -> None:
        assert _count_errors("! File ended while scanning use of \\textbf .\n") == 1

    def test_ignores_ordinary_log_noise(self) -> None:
        log = (
            "This is pdfTeX, Version 3.141592653\n"
            "(/usr/local/texlive/2026/texmf-dist/tex/latex/base/article.cls)\n"
            "Output written on main.pdf (2 pages, 125743 bytes).\n"
        )
        assert _count_errors(log) == 0

    def test_a_clean_log_counts_zero(self) -> None:
        assert _count_errors("") == 0


class TestFinishDoesNotClobberACancellation:
    def test_a_cancelled_job_keeps_its_status(self, compile_session) -> None:
        # The API kills the container, which makes the compile fail. Writing that
        # failure over the cancellation would report something untrue.
        from src.compiles.models import STATUS_CANCELLED, STATUS_FAILURE
        from src.compiles.service import create_job

        project = _make_project(compile_session)
        job = create_job(compile_session, project)
        job.status = STATUS_CANCELLED
        compile_session.add(job)
        compile_session.commit()

        _finish(compile_session, job, STATUS_FAILURE, exit_code=137, duration_ms=800)

        compile_session.refresh(job)
        assert job.status == STATUS_CANCELLED
        # The measurements are still recorded.
        assert job.exit_code == 137
        assert job.duration_ms == 800

    def test_a_running_job_takes_the_new_status(self, compile_session) -> None:
        from src.compiles.models import STATUS_SUCCESS
        from src.compiles.service import create_job

        project = _make_project(compile_session)
        job = create_job(compile_session, project)
        job.status = "running"
        compile_session.add(job)
        compile_session.commit()

        _finish(compile_session, job, STATUS_SUCCESS, exit_code=0, duration_ms=1400)

        compile_session.refresh(job)
        assert job.status == STATUS_SUCCESS


class TestPerProjectDirectories:
    """Two projects must not share a directory a compile can write.

    The TeX cache has to be writable: luaotfload aborts with "no writeable
    cache path, quiting" if TEXMFVAR or TEXMFCACHE is read-only, and it will not
    read a seeded cache through one variable while writing through the other
    (measured three ways). So one shared cache is one directory every tenant
    writes and every other tenant reads. `openout_any = p` blocks a document
    writing there directly, which narrows it to the allowlisted helpers -- and
    ADR 0009 is explicit that the allowlist is not the barrier.
    """

    def test_cache_is_per_project(self, tmp_path: Path) -> None:
        settings = Settings(
            database_url="sqlite:///unused.db",
            compile_cache_dir=str(tmp_path / "texcache"),
        )

        assert _cache_dir(settings, 1) != _cache_dir(settings, 2)
        assert _cache_dir(settings, 1).parent == Path(settings.compile_cache_dir)

    def test_a_project_keeps_one_cache_across_compiles(self, tmp_path: Path) -> None:
        # Per project rather than per job, so the 0.6s seed and the warm font
        # database survive between a project's own compiles -- 0.8s against
        # 12.1s on lualatex, measured.
        settings = Settings(
            database_url="sqlite:///unused.db",
            compile_cache_dir=str(tmp_path / "texcache"),
        )

        assert _cache_dir(settings, 7) == _cache_dir(settings, 7)

    def test_cache_and_work_are_separate_trees(self, tmp_path: Path) -> None:
        settings = Settings(
            database_url="sqlite:///unused.db",
            compile_work_dir=str(tmp_path / "work"),
            compile_cache_dir=str(tmp_path / "texcache"),
        )

        job = CompileJob(project_id=1, engine="pdflatex")
        assert _cache_dir(settings, 1) != work_dir_for_job(settings, job)
