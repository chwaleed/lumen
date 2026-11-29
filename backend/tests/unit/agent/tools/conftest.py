"""The shared fixtures every tool test in Phase 2 is written against.

Each fixture builds its own file-backed SQLite engine and pops it from
`_engines` on teardown, like `tests/unit/agent/test_apply.py`. The suite-wide
`session -> migrated_settings -> settings` chain is deliberately not used: those
fixtures share one cached `get_settings()`, and a tool test that tightens a
ceiling needs a `Settings` nobody else can see.
"""
from pathlib import Path

import pytest
from sqlmodel import Session, select

from src.agent.models import AgentTask, TASK_CANCELLED, TASK_QUEUED
from src.agent.tools.base import ToolContext
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.service import create_file_snapshot


def _nest_entry(session, project_id: int, folder: str, name: str, content: str):
    """Create project_id:/folder/name holding `content`, and return the entry.

    Copied from Phase 1's `test_overlay.py` rather than imported: importlib
    import-mode gives each test tree its own module namespace, and reaching
    across them is what makes one tree's refactor break another's.
    """
    parent = session.exec(
        select(FileEntry).where(
            FileEntry.project_id == project_id,
            FileEntry.name == folder,
            FileEntry.type == "folder",
        )
    ).first()
    if parent is None:
        parent = FileEntry(project_id=project_id, name=folder, type="folder")
        session.add(parent)
        session.commit()
        session.refresh(parent)
    entry = FileEntry(project_id=project_id, name=name, type="file",
                      parent_id=parent.id)
    session.add(entry)
    session.commit()
    session.refresh(entry)
    create_file_snapshot(session, entry.id, content)
    session.commit()
    return entry


@pytest.fixture()
def _nest():
    """The helper above, as a fixture, so test bodies can take it by name."""
    return _nest_entry


@pytest.fixture()
def fixture(tmp_path: Path):
    """(settings, engine, project_id, entry_id, task_id).

    `appendix/intro.tex` shares a basename with `chapters/intro.tex` on purpose:
    that pair is what a tool reporting basenames collapses into one file.
    """
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    url = f"sqlite:///{(tmp_path / 'tools.db').as_posix()}"
    # Output and work dirs under tmp_path, because the job fixtures below write
    # real log and synctex files and `output_path` refuses anything resolving
    # outside the configured root.
    settings = Settings(
        database_url=url,
        compile_output_dir=str(tmp_path / "out"),
        compile_work_dir=str(tmp_path / "work"),
    )
    (tmp_path / "out").mkdir(exist_ok=True)
    (tmp_path / "work").mkdir(exist_ok=True)
    init_db(settings)
    engine = get_engine(settings)

    with Session(engine) as session:
        user = User(name="O", email="tools@example.com",
                    password_hash=hash_password("password123"))
        session.add(user)
        session.commit()
        session.refresh(user)
        project = Project(name="P", user_id=user.id)
        session.add(project)
        session.commit()
        session.refresh(project)

        entry = FileEntry(project_id=project.id, name="main.tex", type="file")
        session.add(entry)
        session.commit()
        session.refresh(entry)
        create_file_snapshot(session, entry.id, "Hello world")

        _nest_entry(session, project.id, "chapters", "intro.tex", "Chapter intro")
        _nest_entry(session, project.id, "appendix", "intro.tex", "Appendix intro")

        # An uploaded asset: `file_url` set and `size_bytes` populated, which is
        # the only entry kind where that column means anything.
        session.add(FileEntry(project_id=project.id, name="fig.png", type="file",
                              file_url="https://example.invalid/fig.png",
                              mime_type="image/png", size_bytes=1234))

        task = AgentTask(project_id=project.id, user_id=user.id, prompt="p",
                         mode="review", status=TASK_QUEUED, max_iterations=25,
                         max_compiles=20, max_tokens=2_000_000)
        session.add(task)
        session.commit()
        session.refresh(task)

        yield settings, engine, project.id, entry.id, task.id

    _engines.pop(url, None)
    engine.dispose()


def _ctx_for(engine, settings, task_id: int) -> ToolContext:
    with Session(engine) as session:
        task = session.get(AgentTask, task_id)
        return ToolContext(
            task_id=task.id,
            project_id=task.project_id,
            user_id=task.user_id,
            # A factory, not this session: it is closed by the time a tool runs.
            session_factory=lambda: Session(engine),
            settings=settings,
        )


@pytest.fixture()
def ctx(fixture) -> ToolContext:
    settings, engine, _, _, task_id = fixture
    return _ctx_for(engine, settings, task_id)


@pytest.fixture()
def other_ctx(fixture) -> ToolContext:
    """A second task on the SAME project, so overlay isolation can be asserted.

    Terminal, because the partial unique index allows one active task per
    project -- a second queued task passes on SQLite and fails on Postgres. A
    task on a *different* project would make the entry-keyed resolvers raise
    instead of falling through to the snapshot, which is not what isolation
    means here.
    """
    settings, engine, project_id, _, _ = fixture
    with Session(engine) as session:
        first = session.exec(select(AgentTask)).one()
        other = AgentTask(project_id=project_id, user_id=first.user_id,
                          prompt="other", mode="review", status=TASK_CANCELLED,
                          max_iterations=25, max_compiles=20,
                          max_tokens=2_000_000)
        session.add(other)
        session.commit()
        session.refresh(other)
        other_id = other.id
    return _ctx_for(engine, settings, other_id)


# --------------------------------------------------------------------------
# Content variants. Snapshots are append-only and the latest wins, so each of
# these appends a new `main.tex` snapshot rather than rewriting one -- which is
# also closer to what a real edit does.
# --------------------------------------------------------------------------

def _set_main(engine, entry_id: int, content: str) -> None:
    with Session(engine) as session:
        create_file_snapshot(session, entry_id, content)
        session.commit()


# Every line must contain the search pattern verbatim, or a test asserting an
# ordering over hits asserts over hits that were never produced. An earlier
# draft used a capitalised heading and a hyphenated label, so the pattern
# matched neither and `.index("heading")` raised instead of testing ranking.
PATTERN = "compile latency"
RANKED = "\n".join([
    r"\section{compile latency}",           # 1 heading
    r"\label{compile latency}",             # 2 label
    r"\index{compile latency}",             # 3 index
    "We care about compile latency here.",  # 4 first paragraph
    "",
    "Later prose mentions compile latency again.",  # 6 body
])


@pytest.fixture()
def ranked_ctx(fixture) -> ToolContext:
    settings, engine, _, entry_id, task_id = fixture
    _set_main(engine, entry_id, RANKED)
    return _ctx_for(engine, settings, task_id)


@pytest.fixture()
def repeated_ctx(fixture) -> ToolContext:
    """`main.tex` is exactly `a a a`: three non-overlapping matches."""
    settings, engine, _, entry_id, task_id = fixture
    _set_main(engine, entry_id, "a a a")
    return _ctx_for(engine, settings, task_id)


@pytest.fixture()
def overlapping_ctx(fixture) -> ToolContext:
    """`main.tex` is exactly `aaa`.

    `count_overlapping("aaa", "aa")` is 2, so `edit_file` must refuse. `str.count`
    would have said 1 and silently edited the leftmost -- the defect Phase 1 fixed.
    """
    settings, engine, _, entry_id, task_id = fixture
    _set_main(engine, entry_id, "aaa")
    return _ctx_for(engine, settings, task_id)


@pytest.fixture()
def flat_ctx(fixture) -> ToolContext:
    """A project with no sectioning command anywhere, for B6.

    Written explicitly rather than relying on `fixture` happening to contain
    none, so a later change to `fixture` cannot quietly turn B6 into a test of
    something else.
    """
    settings, engine, project_id, entry_id, task_id = fixture
    _set_main(engine, entry_id, "Just prose.\nMore prose, still no sectioning.\n")
    with Session(engine) as session:
        for entry in session.exec(select(FileEntry).where(
                FileEntry.project_id == project_id,
                FileEntry.type == "file")).all():
            if entry.file_url is None and entry.id != entry_id:
                create_file_snapshot(session, entry.id, "Prose only.\n")
        session.commit()
    return _ctx_for(engine, settings, task_id)


@pytest.fixture()
def big_file(fixture):
    """`chapters/long.tex`: 100 lines of `line N`, over every ceiling a test sets."""
    from types import SimpleNamespace
    _, engine, project_id, _, _ = fixture
    content = "\n".join(f"line {n}" for n in range(1, 101))
    with Session(engine) as session:
        _nest_entry(session, project_id, "chapters", "long.tex", content)
    return SimpleNamespace(path="chapters/long.tex",
                           size_bytes=len(content.encode("utf-8")),
                           total_lines=100)


# Five chapters, each >= 4 KB in lines of <= 200 chars. The byte sizes are
# load-bearing: B17 asserts two-stage retrieval costs a fraction of reading the
# chapters whole, and on a toy fixture the outline and hit reprs alone exceed
# the chapters, so the assertion fails against a correct implementation.
_FILLER = ("Prose about typesetting that carries no search term at all, long "
           "enough to give the chapter real weight without any one line "
           "running past two hundred characters.")


def _chapter(title: str, widgets: int, *, heading_first: bool = False) -> str:
    lines = [rf"\section{{{title}}}"] if heading_first else []
    for n in range(1, 41):
        lines.append(f"{_FILLER} Paragraph {n}.")
        if widgets and n % (40 // widgets) == 0 and widgets > 0:
            lines.append(f"This paragraph discusses a widget in passing, number {n}.")
    return "\n".join(lines) + "\n"


@pytest.fixture()
def big_search_ctx(fixture) -> ToolContext:
    settings, engine, project_id, entry_id, task_id = fixture
    _set_main(engine, entry_id, "\\input{chapters/one}\n")
    # `chapters/three.tex` opens at LINE 1 with the heading, so a scope taken
    # from outline() resolves there, and holds exactly three lowercase
    # `widget` hits. The heading is `Widgets` -- capitalised, so the lowercase
    # pattern does not match it, which is why the count is three and not four.
    plan = [("one", 12, False), ("two", 12, False), ("three", 3, True),
            ("four", 13, False), ("five", 0, False)]
    with Session(engine) as session:
        for name, widgets, heading_first in plan:
            _nest_entry(session, project_id, "chapters", f"{name}.tex",
                        _chapter("Widgets" if heading_first else name.title(),
                                 widgets, heading_first=heading_first))
    return _ctx_for(engine, settings, task_id)


# --------------------------------------------------------------------------
# Compile-job helpers, for `locate` (Task 6), `run_compile` (Task 8) and
# `read_log` (Task 9). Rows are inserted directly rather than claimed, because
# claiming is the thing those tasks put under test, and there is no worker in
# the unit suite to drain a queue.
# --------------------------------------------------------------------------

_SYNCTEX = b"""SyncTeX Version:1
Input:1:/work/main.tex
Input:2:/work/chapters/intro.tex
Content:
{1
[1,10:100,200
h1,12:100,200
]
}
{2
[2,40:100,200
h2,41:100,200
v2,45:100,200
]
}
"""


def _write_output(settings: Settings, relative: str, data: bytes) -> str:
    """Write under `compile_output_dir` and return the RELATIVE path.

    Relative, because that is what the column holds -- `models.py` says so and
    `output_path` is what resolves it. A fixture storing an absolute path would
    let a tool pass while reading it the wrong way.
    """
    import gzip

    target = Path(settings.compile_output_dir) / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(gzip.compress(data) if relative.endswith(".gz") else data)
    return relative


@pytest.fixture()
def compiled_ctx(fixture) -> ToolContext:
    """A task with one successful compile whose synctex is on disk.

    Page 1 maps into `main.tex`, page 2 into `chapters/intro.tex`, so `locate`
    has two distinct pages to resolve and a wrong tag-to-file map shows up as
    the wrong file rather than as no answer.
    """
    from src.compiles.models import STATUS_SUCCESS, CompileJob

    settings, engine, project_id, _, task_id = fixture
    relative = _write_output(settings, f"{project_id}/agent/main.synctex.gz", _SYNCTEX)
    with Session(engine) as session:
        session.add(CompileJob(project_id=project_id, engine="pdflatex",
                               status=STATUS_SUCCESS, agent_task_id=task_id,
                               synctex_path=relative))
        session.commit()
    return _ctx_for(engine, settings, task_id)


@pytest.fixture()
def _settled_job(fixture):
    """Insert a settled job carrying `log`, written to the output directory.

    Defaults to this task; pass `agent_task_id=None` for a human compile, which
    is what `read_log`'s scoping test needs to have something to exclude.
    """
    from src.compiles.models import STATUS_FAILURE, CompileJob

    settings, engine, project_id, _, task_id = fixture
    counter = {"n": 0}

    def insert(*, log: str, agent_task_id: int | None = ...,
               status: str = STATUS_FAILURE) -> int:
        counter["n"] += 1
        owner = task_id if agent_task_id is ... else agent_task_id
        relative = _write_output(
            settings, f"{project_id}/job-{counter['n']}/main.log",
            log.encode("utf-8"),
        )
        with Session(engine) as session:
            job = CompileJob(project_id=project_id, engine="pdflatex",
                             status=status, agent_task_id=owner,
                             log_path=relative)
            session.add(job)
            session.commit()
            session.refresh(job)
            return job.id

    return insert


@pytest.fixture()
def settle_next_job(fixture):
    """Drive the oldest queued job to `status`, so `run_compile` returns.

    `run_compile` inserts a job and then polls for it to settle. Nothing drains
    the queue in the unit suite, so without this the tool would block until its
    own timeout and every test would measure the timeout instead of the tool.
    """
    from src.compiles.models import STATUS_QUEUED, CompileJob

    _, engine, _, _, _ = fixture

    def settle(status: str, *, error_count: int = 0, duration_ms: int = 1234) -> int | None:
        with Session(engine) as session:
            job = session.exec(
                select(CompileJob)
                .where(CompileJob.status == STATUS_QUEUED)
                .order_by(CompileJob.created_at, CompileJob.id)
            ).first()
            if job is None:
                return None
            job.status = status
            job.error_count = error_count
            job.duration_ms = duration_ms
            session.add(job)
            session.commit()
            return job.id

    return settle


@pytest.fixture()
def jobs(fixture):
    """`jobs.running(...)` / `jobs.queued(...)` for the claim-partition tests."""
    from types import SimpleNamespace

    from src.compiles.models import STATUS_QUEUED, STATUS_RUNNING, CompileJob

    _, engine, project_id, _, task_id = fixture

    def insert(status: str, *, count: int = 1, agent_task_id: int | None = None):
        ids = []
        with Session(engine) as session:
            for _ in range(count):
                job = CompileJob(project_id=project_id, engine="pdflatex",
                                 status=status, agent_task_id=agent_task_id)
                session.add(job)
                session.commit()
                session.refresh(job)
                ids.append(job.id)
        return ids

    return SimpleNamespace(
        running=lambda count=1, agent_task_id=None: insert(
            STATUS_RUNNING, count=count, agent_task_id=agent_task_id),
        queued=lambda count=1, agent_task_id=None: insert(
            STATUS_QUEUED, count=count, agent_task_id=agent_task_id),
        agent_task_id=task_id,
    )
