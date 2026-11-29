# Agent Phase 1 — Staging and Apply: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Spec:** [`2026-11-29-automated-agent-design.md`](../specs/2026-11-29-automated-agent-design.md)
**Decisions:** [ADR 0007](../../decisions/0007-append-only-full-content-snapshots.md), [ADR 0012](../../decisions/0012-dbos-for-durability-not-for-replay.md)
**Status:** Not started

**Goal:** A staged set of edits can be written to an overlay, compiled so the PDF
reflects them, reviewed as a diff, accepted per file into ordinary snapshots, and
undone — with **no model, no API key and no DBOS anywhere in this phase.**

**Architecture:** Edits live in an `agent_file_edits` overlay table as string
*replacements* rather than resulting content. `materialise_project` grows a
`content_resolver` so a compile can see overlay content without the compile
module learning about the agent. Accept re-applies the replacements to the file's
current content, which makes a human edit elsewhere in the same file a non-event
rather than a conflict.

**Tech Stack:** Python 3.12, FastAPI, SQLModel/SQLAlchemy 2, Alembic, Postgres 16
(SQLite in tests), pytest.

## Global Constraints

Copied from the spec and the repository's own rules. Every task's requirements
implicitly include this section.

- **Backend layout:** one package per domain under `src/` with `models.py`,
  `schemas.py`, `router.py`, `service.py`. Routers stay thin; validation and DB
  work live in `service.py`.
- **Migrations:** every schema change needs an Alembic revision. `init_db` runs
  `alembic upgrade head` at startup (ADR 0002), so **a revision that cannot
  apply stops the application booting** — never write one that can fail on
  existing data.
- **Never** call `create_all` in `src/`.
- **Config:** all settings go through `Settings` in `src/core/config.py`. No bare
  `os.getenv` outside a `__main__` entrypoint.
- **API shape:** every endpoint returns `{success, message, data}` through
  `ApiResponseBuilder`. Another user's resource returns **404**, never 403
  (ADR 0003).
- **Snapshots are append-only** (ADR 0007). Nothing in this phase deletes or
  mutates a `file_snapshots` row. Undo writes *new* snapshots.
- **Tests:** a feature owns a folder of the same name in every test tree
  (ADR 0004) — so `backend/tests/unit/agent/` and `backend/tests/api/agent/`.
- **Commits:** one logical change per commit, imperative subject under ~72
  chars, body explains *why*. **Never** add `Co-Authored-By`, "Generated with"
  lines, or any AI attribution.
- **Model/provider:** none. This phase must pass with `ANTHROPIC_API_KEY` unset.
- **Run the suite with** `cd backend && python -m pytest`.

---

## The five phases, and the gate on each

The user requirement this plan exists to serve: **no phase begins until the
previous one is proven end to end.** Each gate below is a demonstration, not a
green test run — tests prove units, the gate proves the phase.

| Phase | Builds | Needs a model? | Plan |
|---|---|---|---|
| **1** | Overlay, materialisation, accept/reject/undo | No | **this document** |
| 2 | The nine tools | No | written after Phase 1's gate |
| 3 | The graph and the brakes | Yes | after Phase 2 |
| 4 | DBOS worker, recovery, sweeper | Yes | after Phase 3 |
| 5 | API, panel, LangSmith | Yes | after Phase 4 |

### Gate 1 — Phase 1 is done when all of these hold

Each is an acceptance test, written as given/when/then so it can be failed.

**A1. Staged edits reach the PDF without touching the project.**
Given a project whose `main.tex` contains `Hello world`, and an overlay row for
task T replacing `Hello` with `Goodbye`;
when the project is materialised with task T's resolver and compiled;
then the PDF text contains `Goodbye`, and `get_latest_file_snapshot` for
`main.tex` still returns `Hello world` — the project is untouched.

**A2. A compile outside the task is unaffected.**
Same fixture; when materialised with **no** resolver and compiled;
then the PDF contains `Hello`, proving the overlay leaks nowhere.

**A3. Replacements compose in order.**
Given two overlay replacements for one path, the second written against the
result of the first;
when `preview_content` is recomputed;
then it reflects both, applied in write order.

**A4. An ambiguous or absent replacement is refused at write time.**
When a replacement's `old_string` appears zero times, the write is rejected
naming the string; when it appears more than once and `replace_all` is false,
the write is rejected naming the count. Neither leaves a row behind.

**A5. A clean accept writes ordinary snapshots and matches the preview.**
Given an overlay whose `base_content_sha256` equals the file's current hash;
when accepted;
then a new `file_snapshots` row exists whose `content` equals
`preview_content`, whose `version` is previous + 1, whose `content_hash` is
correct, and the overlay row is `applied` with `applied_snapshot_id` set.

**A6. A human edit elsewhere in the same file is not a conflict.**
Given an overlay replacing text in paragraph 1, and a human snapshot since
written that changed paragraph 9 only;
when accepted;
then it **applies**, the result contains both changes, and the response flags
that the applied result differs from the reviewed preview.

**A7. A human edit to the same region is a conflict, and changes nothing.**
Given an overlay whose `old_string` no longer appears in the current content;
when accepted;
then the overlay row is `conflicted`, **no snapshot is written**, and the file's
latest version is unchanged.

**A8. Accept is per file, and one conflict does not sink the rest.**
Given three overlay rows, one of them conflicting;
when accept is called with all three paths;
then the two clean ones are `applied`, the third is `conflicted`, and the two
applied snapshots exist. Calling accept again with only the conflicted path
leaves it conflicted and writes nothing.

**A9. Accept is atomic within its subset.**
Given two clean overlay rows where writing the second will fail (forced by a
project-size ceiling);
when accept is called with both;
then **neither** snapshot exists and both rows are still `pending`.

**A10. Accept refuses to exceed the project byte ceiling.**
Given an overlay whose applied content would push the project past
`project_max_bytes`;
when accepted;
then it is refused, nothing is written, and the message names the ceiling.

**A11. Reject discards the overlay and leaves no trace in the project.**
When a task is rejected, its overlay rows are `rejected`, and the project's
snapshots are byte-identical to before the task existed.

**A12. Undo restores content by writing new snapshots.**
Given an accepted task; when undone;
then the file's latest content equals the pre-accept content, the restoring
snapshot is a **new** row with a higher version, and **no row was deleted or
mutated** — asserted by comparing the full snapshot history before and after.

**A13. Undo of a created file deletes the entry it created.**
Given an accepted task that created `appendix.tex`; when undone;
then no `file_entries` row for `appendix.tex` remains, because nothing preceded
it to restore.

**A14. Undo is refused when the file moved after accept.**
Given an accepted task, and a human snapshot written afterwards;
when undone;
then it is refused with 409, nothing is written, and the check happens **inside
the transaction** — proven by a test that mutates the file between the
availability check and the undo call.

**A15. The suite is green and the sandbox suite still passes.**
`cd backend && python -m pytest` passes with no skips added, and
`cd compile && TMPDIR="$HOME" ./verify.sh` still reports 0 failures.

**A16. No model, no key, no network.**
The whole phase passes with `ANTHROPIC_API_KEY` unset and no outbound network
call. Asserted by grepping the new code for `anthropic`, `httpx`, `requests` and
finding nothing.

---

## File Structure

New package `src/agent/`, following the one-package-per-domain rule.

| File | Responsibility |
|---|---|
| `src/agent/__init__.py` | empty |
| `src/agent/models.py` | `AgentTask`, `AgentStep`, `AgentFileEdit` — tables only, no logic |
| `src/agent/replacements.py` | the pure string-replacement engine. No DB, no imports from `src.agent.*` |
| `src/agent/overlay.py` | reading and writing overlay rows, and recomputing `preview_content` |
| `src/agent/apply.py` | accept, reject, undo — the transaction boundaries |
| `src/agent/schemas.py` | request/response shapes used by Phase 5's router; defined here so `apply.py` has return types |
| `alembic/versions/20261129_0003_create_agent_tables.py` | the three tables |

Modified:

| File | Change |
|---|---|
| `src/compiles/service.py:35-67` | `materialise_project` grows `content_resolver` |
| `src/core/config.py` | `agent_max_file_bytes` |

Tests: `backend/tests/unit/agent/` (`test_replacements.py`, `test_overlay.py`,
`test_apply.py`), `backend/tests/unit/compiles/test_service.py` (resolver),
`backend/tests/integration/compiles/test_overlay_compile.py` (A1/A2).

`replacements.py` is deliberately separate from `overlay.py`: it is the only
part of this phase with interesting logic and no I/O, so it should be testable
without a database and reusable by Phase 2's `edit_file` tool unchanged.

---

### Task 1: `content_resolver` on `materialise_project`

**Files:**
- Modify: `backend/src/compiles/service.py:35-67`
- Test: `backend/tests/unit/compiles/test_service.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `materialise_project(session, project, settings, work_dir, content_resolver: Callable[[FileEntry], str | None] | None = None) -> list[str]`.
  A resolver returning `None` means "no opinion, use the latest snapshot".
  Consulted **only** in the snapshot branch, never for `file_url` entries.

- [ ] **Step 1: Write the failing tests**

Add to `backend/tests/unit/compiles/test_service.py`:

```python
class TestMaterialiseContentResolver:
    """The agent compiles its staged edits without `compiles` knowing about it.

    An injected callable rather than a query into the agent's overlay: `compiles`
    is the older module and must not depend on the newer one.
    """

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
```

Add this helper near the top of the same file, after the existing imports:

```python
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
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd backend && python -m pytest tests/unit/compiles/test_service.py -k ContentResolver -v`
Expected: FAIL — `materialise_project() got an unexpected keyword argument 'content_resolver'`.

- [ ] **Step 3: Add the parameter**

In `backend/src/compiles/service.py`, change the signature and the snapshot
branch only:

```python
def materialise_project(
    session: Session,
    project: Project,
    settings: Settings,
    work_dir: Path,
    content_resolver: Callable[[FileEntry], str | None] | None = None,
) -> list[str]:
    """Write the project's current files into work_dir, and return their paths.

    work_dir is reused across compiles so latexmk's .aux and .fdb_latexmk survive;
    anything materialised by a previous run and since deleted is pruned, while
    latexmk's own artifacts are left alone.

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

    _prune_removed(work_dir, written)
    return written
```

Add `from collections.abc import Callable` to the imports at the top of the file.

- [ ] **Step 4: Run the tests to verify they pass, and nothing regressed**

Run: `cd backend && python -m pytest tests/unit/compiles tests/integration -q`
Expected: PASS, with the four new tests included and no existing test changed.

- [ ] **Step 5: Commit**

```bash
git add backend/src/compiles/service.py backend/tests/unit/compiles/test_service.py
git commit -m "Let a caller substitute file content when materialising" -m "The agent has to compile edits that are not in the project yet, and the
overlay they live in is a database table rather than a filesystem. Without this
it would compile stale project state -- fixing errors its own edits already
fixed and missing the ones they introduced.

An injected callable rather than a query into the agent's tables: compiles is
the older module and must not learn about agent. Consulted only in the snapshot
branch, so S3-backed assets are excluded for free -- they have no snapshot to
override, which is the same reason the agent cannot edit one.

Default is unchanged behaviour, and the rewrite-only-if-changed check stays,
because an unchanged mtime is what stops latexmk redoing finished work."
```

---

### Task 2: the three agent tables

**Files:**
- Create: `backend/src/agent/__init__.py` (empty)
- Create: `backend/src/agent/models.py`
- Create: `backend/alembic/versions/20261129_0003_create_agent_tables.py`
- Test: `backend/tests/unit/agent/test_models.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `AgentTask`, `AgentStep`, `AgentFileEdit` SQLModel classes, and the
  status constants `TASK_QUEUED/RUNNING/AWAITING_REVIEW/COMPLETED/REJECTED/FAILED/CANCELLED`
  and `EDIT_PENDING/APPLIED/CONFLICTED/REJECTED`, plus `OP_EDIT = "edit"` and
  `OP_CREATE = "create"`.

- [ ] **Step 1: Write the failing test**

Create `backend/tests/unit/agent/test_models.py`:

```python
"""The tables exist, the invariants are the database's, and the enums are shared.

The partial unique index is the isolation guarantee the spec leans on: not "the
UI prevents a second run" but "the database refuses one".
"""
from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlmodel import Session

from src.agent.models import (
    AgentFileEdit,
    AgentStep,
    AgentTask,
    EDIT_PENDING,
    OP_EDIT,
    TASK_AWAITING_REVIEW,
    TASK_QUEUED,
)
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db


@pytest.fixture()
def agent_settings(tmp_path: Path):
    url = f"sqlite:///{(tmp_path / 'agent.db').as_posix()}"
    settings = Settings(database_url=url)
    init_db(settings)
    yield settings
    engine = _engines.pop(url, None)
    if engine is not None:
        engine.dispose()


def _task(session: Session, project_id: int, user_id: int, status: str = TASK_QUEUED) -> AgentTask:
    task = AgentTask(
        project_id=project_id, user_id=user_id, prompt="fix it",
        mode="review", status=status,
        max_iterations=25, max_compiles=20, max_tokens=2_000_000,
    )
    session.add(task)
    session.commit()
    session.refresh(task)
    return task


def test_migration_creates_the_three_tables(agent_settings: Settings) -> None:
    names = set(inspect(get_engine(agent_settings)).get_table_names())
    assert {"agent_tasks", "agent_steps", "agent_file_edits"} <= names


def test_a_task_round_trips(agent_settings: Settings) -> None:
    engine = get_engine(agent_settings)
    with Session(engine) as session:
        user_id, project_id = _seed_owner(session)
        task = _task(session, project_id, user_id)

        assert task.id is not None
        assert task.iterations_used == 0
        assert task.cost_microdollars == 0
        assert task.retrieval_missed is False


def test_steps_are_unique_on_task_and_seq(agent_settings: Settings) -> None:
    # This is the idempotency key, not housekeeping: a replayed step must be a
    # no-op rather than a second row.
    engine = get_engine(agent_settings)
    with Session(engine) as session:
        user_id, project_id = _seed_owner(session)
        task = _task(session, project_id, user_id)
        session.add(AgentStep(task_id=task.id, seq=1, node="plan", iteration=0))
        session.commit()

        session.add(AgentStep(task_id=task.id, seq=1, node="act", iteration=0))
        with pytest.raises(Exception):
            session.commit()


def test_one_overlay_row_per_task_and_path(agent_settings: Settings) -> None:
    engine = get_engine(agent_settings)
    with Session(engine) as session:
        user_id, project_id = _seed_owner(session)
        task = _task(session, project_id, user_id)
        session.add(AgentFileEdit(
            task_id=task.id, path="main.tex", op=OP_EDIT,
            edits=[], preview_content="x", status=EDIT_PENDING,
        ))
        session.commit()

        session.add(AgentFileEdit(
            task_id=task.id, path="main.tex", op=OP_EDIT,
            edits=[], preview_content="y", status=EDIT_PENDING,
        ))
        with pytest.raises(Exception):
            session.commit()


def test_only_one_active_task_per_project(agent_settings: Settings) -> None:
    engine = get_engine(agent_settings)
    if engine.dialect.name != "postgresql":
        pytest.skip("partial unique index is enforced on Postgres only")
    with Session(engine) as session:
        user_id, project_id = _seed_owner(session)
        _task(session, project_id, user_id, TASK_AWAITING_REVIEW)

        with pytest.raises(Exception):
            _task(session, project_id, user_id, TASK_QUEUED)


def _seed_owner(session: Session) -> tuple[int, int]:
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    user = User(name="O", email="agent@example.com",
                password_hash=hash_password("password123"))
    session.add(user)
    session.commit()
    session.refresh(user)
    project = Project(name="P", user_id=user.id)
    session.add(project)
    session.commit()
    session.refresh(project)
    return user.id, project.id
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd backend && python -m pytest tests/unit/agent/test_models.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'src.agent'`.

- [ ] **Step 3: Write the models**

Create `backend/src/agent/__init__.py` as an empty file. Create
`backend/src/agent/models.py`:

```python
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlmodel import Field, SQLModel

from src.core.security import utc_now

TASK_QUEUED = "queued"
TASK_RUNNING = "running"
TASK_AWAITING_REVIEW = "awaiting_review"
TASK_COMPLETED = "completed"
TASK_REJECTED = "rejected"
TASK_FAILED = "failed"
TASK_CANCELLED = "cancelled"

TASK_STATUSES = (
    TASK_QUEUED, TASK_RUNNING, TASK_AWAITING_REVIEW,
    TASK_COMPLETED, TASK_REJECTED, TASK_FAILED, TASK_CANCELLED,
)
# A run holding the project's one active slot. The lock covers awaiting_review
# too, which is why that state needs a TTL.
TASK_ACTIVE_STATUSES = (TASK_QUEUED, TASK_RUNNING, TASK_AWAITING_REVIEW)
TASK_TERMINAL_STATUSES = (TASK_COMPLETED, TASK_REJECTED, TASK_FAILED, TASK_CANCELLED)

MODE_AUTO = "auto"
MODE_REVIEW = "review"

EDIT_PENDING = "pending"
EDIT_APPLIED = "applied"
EDIT_CONFLICTED = "conflicted"
EDIT_REJECTED = "rejected"

OP_EDIT = "edit"
OP_CREATE = "create"


class AgentTask(SQLModel, table=True):
    """One run. Holds the request, the mode, the ceilings and the totals."""

    __tablename__ = "agent_tasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued','running','awaiting_review','completed','rejected','failed','cancelled')",
            name="ck_agent_tasks_status",
        ),
        CheckConstraint("mode IN ('auto','review')", name="ck_agent_tasks_mode"),
        Index("idx_agent_tasks_status_created", "status", "created_at"),
        Index("idx_agent_tasks_project_created", "project_id", "created_at"),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    project_id: int = Field(sa_column=Column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False))
    user_id: int = Field(sa_column=Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False))

    prompt: str = Field(sa_column=Column(Text, nullable=False))
    mode: str = Field(sa_column=Column(String(20), nullable=False))
    status: str = Field(default=TASK_QUEUED, sa_column=Column(
        String(20), nullable=False, server_default=TASK_QUEUED))

    # DBOS handles, unused until Phase 4. Nullable so this phase never sets them.
    workflow_id: str | None = Field(default=None, sa_column=Column(String(128), nullable=True))
    workflow_version: str | None = Field(default=None, sa_column=Column(String(64), nullable=True))

    # Snapshotted at submit so the limits a run started under cannot move.
    max_iterations: int = Field(sa_column=Column(Integer, nullable=False))
    max_compiles: int = Field(sa_column=Column(Integer, nullable=False))
    max_tokens: int = Field(sa_column=Column(Integer, nullable=False))
    deadline_at: datetime | None = Field(default=None, sa_column=Column(
        DateTime(timezone=True), nullable=True))
    review_expires_at: datetime | None = Field(default=None, sa_column=Column(
        DateTime(timezone=True), nullable=True))

    iterations_used: int = Field(default=0, sa_column=Column(
        Integer, nullable=False, server_default="0"))
    compiles_used: int = Field(default=0, sa_column=Column(
        Integer, nullable=False, server_default="0"))

    # Four counters, not two: `input_tokens` from the API is the uncached
    # remainder only, and a cached run is mostly reads at 0.1x.
    input_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    cache_creation_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    cache_read_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    output_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    cost_microdollars: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))

    # The instrument behind the cost/benefit rule in the spec.
    retrieval_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    retrieval_missed: bool = Field(default=False, sa_column=Column(
        Boolean, nullable=False, server_default="false"))

    halt_reason: str | None = Field(default=None, sa_column=Column(String(500), nullable=True))
    summary: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    created_at: datetime = Field(default_factory=utc_now, sa_column=Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()))
    started_at: datetime | None = Field(default=None, sa_column=Column(
        DateTime(timezone=True), nullable=True))
    finished_at: datetime | None = Field(default=None, sa_column=Column(
        DateTime(timezone=True), nullable=True))


class AgentStep(SQLModel, table=True):
    """Append-only transcript. The system of record for what a run did.

    Nothing updates or deletes a row here. A failed step is a row with `error`
    set, not a missing row.
    """

    __tablename__ = "agent_steps"
    __table_args__ = (
        # The idempotency key. A replayed step is a no-op, not a second row.
        Index("uq_agent_steps_task_seq", "task_id", "seq", unique=True),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    task_id: int = Field(sa_column=Column(
        Integer, ForeignKey("agent_tasks.id", ondelete="CASCADE"), nullable=False))
    seq: int = Field(sa_column=Column(Integer, nullable=False))
    node: str = Field(sa_column=Column(String(64), nullable=False))
    iteration: int = Field(sa_column=Column(Integer, nullable=False))

    tool_name: str | None = Field(default=None, sa_column=Column(String(64), nullable=True))
    tool_args_sha256: str | None = Field(default=None, sa_column=Column(String(64), nullable=True))
    result_sha256: str | None = Field(default=None, sa_column=Column(String(64), nullable=True))
    tool_input: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    tool_output: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    message: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    input_tokens: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    cache_creation_tokens: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    cache_read_tokens: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    output_tokens: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    cost_microdollars: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    duration_ms: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    error: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    created_at: datetime = Field(default_factory=utc_now, sa_column=Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()))


class AgentFileEdit(SQLModel, table=True):
    """The overlay. Pending edits live here, never in the project, until accepted.

    `edits` stores the *operations*, not just the result, because accept
    re-applies them to the file's current content: a replacement that still
    matches uniquely is unambiguous however the rest of the file moved.
    """

    __tablename__ = "agent_file_edits"
    __table_args__ = (
        CheckConstraint("op IN ('edit','create')", name="ck_agent_file_edits_op"),
        CheckConstraint(
            "status IN ('pending','applied','conflicted','rejected')",
            name="ck_agent_file_edits_status",
        ),
        Index("uq_agent_file_edits_task_path", "task_id", "path", unique=True),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True))
    task_id: int = Field(sa_column=Column(
        Integer, ForeignKey("agent_tasks.id", ondelete="CASCADE"), nullable=False))
    file_entry_id: int | None = Field(default=None, sa_column=Column(
        Integer, ForeignKey("file_entries.id", ondelete="SET NULL"), nullable=True))
    path: str = Field(sa_column=Column(String(1024), nullable=False))
    op: str = Field(sa_column=Column(String(16), nullable=False))

    # For op=edit: [{"old_string": ..., "new_string": ..., "replace_all": bool}]
    edits: list | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # For op=create: the whole new file.
    content: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    preview_content: str = Field(sa_column=Column(Text, nullable=False))

    base_snapshot_id: int | None = Field(default=None, sa_column=Column(
        Integer, ForeignKey("file_snapshots.id", ondelete="SET NULL"), nullable=True))
    base_content_sha256: str | None = Field(default=None, sa_column=Column(String(64), nullable=True))
    applied_snapshot_id: int | None = Field(default=None, sa_column=Column(
        Integer, ForeignKey("file_snapshots.id", ondelete="SET NULL"), nullable=True))

    status: str = Field(default=EDIT_PENDING, sa_column=Column(
        String(16), nullable=False, server_default=EDIT_PENDING))

    created_at: datetime = Field(default_factory=utc_now, sa_column=Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()))
    applied_at: datetime | None = Field(default=None, sa_column=Column(
        DateTime(timezone=True), nullable=True))
```

- [ ] **Step 4: Write the migration**

Create `backend/alembic/versions/20261129_0003_create_agent_tables.py`:

```python
"""create agent_tasks, agent_steps and agent_file_edits

The partial unique index on active tasks is Postgres-only. SQLite has no partial
unique index with a WHERE clause expressed this way through Alembic's batch
mode, and the test suite runs on SQLite single-threaded where the race it guards
cannot happen -- the same split ADR 0011 already made for SKIP LOCKED.

Revision ID: 20261129_0003
Revises: 20261129_0002
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "20261129_0003"
down_revision = "20261129_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_tasks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(),
                  sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("mode", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="queued"),
        sa.Column("workflow_id", sa.String(length=128), nullable=True),
        sa.Column("workflow_version", sa.String(length=64), nullable=True),
        sa.Column("max_iterations", sa.Integer(), nullable=False),
        sa.Column("max_compiles", sa.Integer(), nullable=False),
        sa.Column("max_tokens", sa.Integer(), nullable=False),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("iterations_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("compiles_used", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cache_creation_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_microdollars", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("retrieval_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("retrieval_missed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("halt_reason", sa.String(length=500), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued','running','awaiting_review','completed','rejected','failed','cancelled')",
            name="ck_agent_tasks_status",
        ),
        sa.CheckConstraint("mode IN ('auto','review')", name="ck_agent_tasks_mode"),
    )
    op.create_index("idx_agent_tasks_status_created", "agent_tasks", ["status", "created_at"])
    op.create_index("idx_agent_tasks_project_created", "agent_tasks", ["project_id", "created_at"])

    # The isolation guarantee with teeth. Postgres only -- see the docstring.
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            """
            CREATE UNIQUE INDEX uq_agent_tasks_active_project
              ON agent_tasks (project_id)
              WHERE status IN ('queued', 'running', 'awaiting_review')
            """
        )

    op.create_table(
        "agent_steps",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_id", sa.Integer(),
                  sa.ForeignKey("agent_tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("node", sa.String(length=64), nullable=False),
        sa.Column("iteration", sa.Integer(), nullable=False),
        sa.Column("tool_name", sa.String(length=64), nullable=True),
        sa.Column("tool_args_sha256", sa.String(length=64), nullable=True),
        sa.Column("result_sha256", sa.String(length=64), nullable=True),
        sa.Column("tool_input", sa.JSON(), nullable=True),
        sa.Column("tool_output", sa.JSON(), nullable=True),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("cache_creation_tokens", sa.Integer(), nullable=True),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("cost_microdollars", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_index("uq_agent_steps_task_seq", "agent_steps", ["task_id", "seq"], unique=True)

    op.create_table(
        "agent_file_edits",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_id", sa.Integer(),
                  sa.ForeignKey("agent_tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("file_entry_id", sa.Integer(),
                  sa.ForeignKey("file_entries.id", ondelete="SET NULL"), nullable=True),
        sa.Column("path", sa.String(length=1024), nullable=False),
        sa.Column("op", sa.String(length=16), nullable=False),
        sa.Column("edits", sa.JSON(), nullable=True),
        sa.Column("content", sa.Text(), nullable=True),
        sa.Column("preview_content", sa.Text(), nullable=False),
        sa.Column("base_snapshot_id", sa.Integer(),
                  sa.ForeignKey("file_snapshots.id", ondelete="SET NULL"), nullable=True),
        sa.Column("base_content_sha256", sa.String(length=64), nullable=True),
        sa.Column("applied_snapshot_id", sa.Integer(),
                  sa.ForeignKey("file_snapshots.id", ondelete="SET NULL"), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("op IN ('edit','create')", name="ck_agent_file_edits_op"),
        sa.CheckConstraint(
            "status IN ('pending','applied','conflicted','rejected')",
            name="ck_agent_file_edits_status",
        ),
    )
    op.create_index("uq_agent_file_edits_task_path", "agent_file_edits",
                    ["task_id", "path"], unique=True)

    # compile_jobs gains the back-reference so an agent build is traceable to its
    # run and the UI can tell one from a user's own.
    op.add_column("compile_jobs", sa.Column("agent_task_id", sa.Integer(), nullable=True))
    op.create_index("idx_compile_jobs_agent_task", "compile_jobs", ["agent_task_id"])


def downgrade() -> None:
    op.drop_index("idx_compile_jobs_agent_task", table_name="compile_jobs")
    op.drop_column("compile_jobs", "agent_task_id")
    op.drop_index("uq_agent_file_edits_task_path", table_name="agent_file_edits")
    op.drop_table("agent_file_edits")
    op.drop_index("uq_agent_steps_task_seq", table_name="agent_steps")
    op.drop_table("agent_steps")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS uq_agent_tasks_active_project")
    op.drop_index("idx_agent_tasks_project_created", table_name="agent_tasks")
    op.drop_index("idx_agent_tasks_status_created", table_name="agent_tasks")
    op.drop_table("agent_tasks")
```

Add `agent_task_id` to `backend/src/compiles/models.py`, after
`container_name`:

```python
    # Set when the agent submitted this build, so it is traceable to its run and
    # the UI can tell an agent build from a user's own.
    agent_task_id: int | None = Field(
        default=None, sa_column=Column(Integer, nullable=True)
    )
```

Register the models so Alembic and `SQLModel.metadata` see them. In
`backend/src/main.py`, beside the other router imports, add:

```python
from src.agent import models as _agent_models  # noqa: F401
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `cd backend && python -m pytest tests/unit/agent tests/unit/db -q`
Expected: PASS. The Postgres-only test skips on SQLite.

Then run the whole suite to prove the new migration does not disturb anything:
`cd backend && python -m pytest -q` — expected PASS.

- [ ] **Step 6: Verify the migration on real Postgres, including the partial index**

Run:

```bash
docker rm -f lumen-agent-mig >/dev/null 2>&1
docker run -d --name lumen-agent-mig -e POSTGRES_PASSWORD=verify \
  -e POSTGRES_DB=agent_mig -p 55441:5432 postgres:16 >/dev/null
sleep 8
cd backend && PYTHONPATH=. python - <<'PY'
from sqlalchemy import text
from src.core.config import Settings
from src.db.migrations import run_migrations
from src.db.session import get_engine
s = Settings(POSTGRES_CONNECTION_STRING="postgresql+psycopg2://postgres:verify@127.0.0.1:55441/agent_mig",
             S3_BUCKET_NAME="b", S3_REGION="us-east-1")
run_migrations(s)
eng = get_engine(s)
with eng.connect() as c:
    idx = c.execute(text("SELECT indexname FROM pg_indexes WHERE tablename='agent_tasks'")).scalars().all()
    assert "uq_agent_tasks_active_project" in idx, idx
    cols = c.execute(text("SELECT column_name FROM information_schema.columns WHERE table_name='compile_jobs'")).scalars().all()
    assert "agent_task_id" in cols
print("postgres migration ok, partial index present")
PY
docker rm -f lumen-agent-mig >/dev/null 2>&1
```

Expected: `postgres migration ok, partial index present`.

- [ ] **Step 7: Commit**

```bash
git add backend/src/agent backend/src/compiles/models.py backend/src/main.py \
        backend/alembic/versions/20261129_0003_create_agent_tables.py \
        backend/tests/unit/agent
git commit -m "Add the three agent tables" -m "agent_tasks holds a run and its snapshotted ceilings, agent_steps is the
append-only transcript, agent_file_edits is the overlay that keeps staged edits
out of the project until someone accepts them.

Two indexes are invariants rather than optimisations. (task_id, seq) on steps is
the idempotency key -- a replayed step has to be a no-op, not a second row. The
partial unique index on active tasks is the isolation guarantee: not 'the UI
prevents a second run' but 'the database refuses one'. That one is Postgres
only, the same split ADR 0011 made for SKIP LOCKED, because the suite runs
single-threaded on SQLite where the race cannot happen.

Four token counters because input_tokens from the API is the uncached remainder
only, and a run with caching on is mostly reads billed at a tenth."
```

---

### Task 3: the replacement engine

**Files:**
- Create: `backend/src/agent/replacements.py`
- Test: `backend/tests/unit/agent/test_replacements.py`

**Interfaces:**
- Consumes: nothing. No database, no imports from elsewhere in `src.agent`.
- Produces:
  - `Replacement(old_string: str, new_string: str, replace_all: bool = False)` — frozen dataclass
  - `ReplacementError(Exception)` with subclasses `NoMatch` and `Ambiguous`
  - `apply_replacement(content: str, replacement: Replacement) -> str`
  - `apply_replacements(content: str, replacements: Sequence[Replacement]) -> str`
  - `from_dicts(raw: Sequence[dict]) -> list[Replacement]` and
    `to_dicts(replacements: Sequence[Replacement]) -> list[dict]` for the JSON column

- [ ] **Step 1: Write the failing tests**

Create `backend/tests/unit/agent/test_replacements.py`:

```python
"""The one piece of this phase with interesting logic and no I/O.

Exact-and-unique string replacement is both the edit primitive and the staleness
check: a replacement that still matches uniquely is unambiguous however the rest
of the file moved. That property is what lets accept re-apply instead of
comparing version numbers, so these tests are the foundation of the conflict
policy rather than a utility's unit tests.
"""
import pytest

from src.agent.replacements import (
    Ambiguous,
    NoMatch,
    Replacement,
    ReplacementError,
    apply_replacement,
    apply_replacements,
    from_dicts,
    to_dicts,
)


class TestApplyReplacement:
    def test_replaces_a_unique_match(self) -> None:
        result = apply_replacement("Hello world", Replacement("Hello", "Goodbye"))
        assert result == "Goodbye world"

    def test_preserves_everything_around_the_match(self) -> None:
        content = "line one\nline two\nline three\n"
        result = apply_replacement(content, Replacement("two", "TWO"))
        assert result == "line one\nline TWO\nline three\n"

    def test_refuses_when_there_is_no_match(self) -> None:
        with pytest.raises(NoMatch) as excinfo:
            apply_replacement("Hello world", Replacement("Nothing", "x"))
        # The message has to name the string, or the agent cannot act on it.
        assert "Nothing" in str(excinfo.value)

    def test_refuses_an_ambiguous_match(self) -> None:
        with pytest.raises(Ambiguous) as excinfo:
            apply_replacement("a b a", Replacement("a", "c"))
        assert "2" in str(excinfo.value)

    def test_replace_all_makes_a_repeated_match_explicit(self) -> None:
        result = apply_replacement("a b a", Replacement("a", "c", replace_all=True))
        assert result == "c b c"

    def test_refuses_an_empty_old_string(self) -> None:
        # str.count("") returns len+1, so an empty needle would look like a
        # thousand matches and replace() would splice between every character.
        with pytest.raises(ReplacementError):
            apply_replacement("anything", Replacement("", "x"))

    def test_a_replacement_that_deletes_is_allowed(self) -> None:
        assert apply_replacement("keep DROP keep", Replacement(" DROP", "")) == "keep keep"

    def test_newlines_and_indentation_are_matched_literally(self) -> None:
        content = "\\begin{itemize}\n  \\item one\n\\end{itemize}"
        result = apply_replacement(content, Replacement("  \\item one", "  \\item two"))
        assert "\\item two" in result

    def test_a_match_that_is_the_whole_content_works(self) -> None:
        assert apply_replacement("all", Replacement("all", "none")) == "none"


class TestApplyReplacements:
    def test_applies_in_order(self) -> None:
        # The second is written against the result of the first, which is the
        # order the agent produced them in.
        result = apply_replacements(
            "one",
            [Replacement("one", "two"), Replacement("two", "three")],
        )
        assert result == "three"

    def test_an_empty_list_returns_the_content_unchanged(self) -> None:
        assert apply_replacements("same", []) == "same"

    def test_the_first_failure_stops_everything(self) -> None:
        # Partial application would leave content nobody authored.
        with pytest.raises(NoMatch):
            apply_replacements(
                "one",
                [Replacement("one", "two"), Replacement("absent", "x")],
            )

    def test_a_later_replacement_can_depend_on_an_earlier_one(self) -> None:
        result = apply_replacements(
            "\\section{Old}\nOld body.",
            [
                Replacement("\\section{Old}", "\\section{New}"),
                Replacement("Old body.", "New body."),
            ],
        )
        assert result == "\\section{New}\nNew body."


class TestJsonRoundTrip:
    def test_round_trips_through_the_json_column_shape(self) -> None:
        originals = [Replacement("a", "b"), Replacement("c", "d", replace_all=True)]
        assert from_dicts(to_dicts(originals)) == originals

    def test_replace_all_defaults_to_false_when_absent(self) -> None:
        assert from_dicts([{"old_string": "a", "new_string": "b"}]) == [
            Replacement("a", "b", replace_all=False)
        ]

    def test_a_malformed_entry_is_refused(self) -> None:
        with pytest.raises(ReplacementError):
            from_dicts([{"old_string": "a"}])
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd backend && python -m pytest tests/unit/agent/test_replacements.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'src.agent.replacements'`.

- [ ] **Step 3: Write the engine**

Create `backend/src/agent/replacements.py`:

```python
"""Exact, unique string replacement.

This is both the agent's edit primitive and its staleness check, which is why it
lives on its own with no I/O. A replacement whose `old_string` still appears
exactly once is unambiguous however the rest of the file changed -- that single
property is what lets accept re-apply an edit to current content instead of
comparing version numbers and giving up on any mismatch.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


class ReplacementError(Exception):
    """A replacement cannot be applied to this content."""


class NoMatch(ReplacementError):
    """`old_string` does not appear. Something changed that region."""


class Ambiguous(ReplacementError):
    """`old_string` appears more than once and `replace_all` was not set."""


@dataclass(frozen=True)
class Replacement:
    old_string: str
    new_string: str
    replace_all: bool = False


def apply_replacement(content: str, replacement: Replacement) -> str:
    if not replacement.old_string:
        # str.count("") is len+1 and str.replace("") splices between every
        # character, so an empty needle is not a degenerate case to handle -- it
        # is a caller bug to refuse.
        raise ReplacementError("old_string must not be empty.")

    occurrences = content.count(replacement.old_string)

    if occurrences == 0:
        raise NoMatch(f"{replacement.old_string!r} does not appear in the file.")

    if occurrences > 1 and not replacement.replace_all:
        raise Ambiguous(
            f"{replacement.old_string!r} appears {occurrences} times. "
            "Include more surrounding context, or set replace_all."
        )

    count = -1 if replacement.replace_all else 1
    return content.replace(replacement.old_string, replacement.new_string, count)


def apply_replacements(content: str, replacements: Sequence[Replacement]) -> str:
    """Apply in order, stopping at the first failure.

    Each replacement is written against the result of the one before it, so
    order matters and a partial application would leave content nobody authored.
    """
    result = content
    for replacement in replacements:
        result = apply_replacement(result, replacement)
    return result


def to_dicts(replacements: Sequence[Replacement]) -> list[dict]:
    return [
        {
            "old_string": r.old_string,
            "new_string": r.new_string,
            "replace_all": r.replace_all,
        }
        for r in replacements
    ]


def from_dicts(raw: Sequence[dict]) -> list[Replacement]:
    replacements: list[Replacement] = []
    for entry in raw:
        if "old_string" not in entry or "new_string" not in entry:
            raise ReplacementError(
                f"A replacement needs old_string and new_string; got {sorted(entry)}."
            )
        replacements.append(
            Replacement(
                old_string=entry["old_string"],
                new_string=entry["new_string"],
                replace_all=bool(entry.get("replace_all", False)),
            )
        )
    return replacements
```

- [ ] **Step 4: Run them to verify they pass**

Run: `cd backend && python -m pytest tests/unit/agent/test_replacements.py -q`
Expected: PASS, 16 tests.

- [ ] **Step 5: Commit**

```bash
git add backend/src/agent/replacements.py backend/tests/unit/agent/test_replacements.py
git commit -m "Add the exact-and-unique replacement engine" -m "This is both the agent's edit primitive and its staleness check, so it has no
I/O and lives on its own. A replacement whose old_string still appears exactly
once is unambiguous however the rest of the file moved, and that property is
what lets accept re-apply an edit to current content rather than compare version
numbers and abort on any mismatch.

Refusing zero matches and refusing an ambiguous match are the whole point, not
error handling bolted on: they are what force the caller to include enough
context to be unambiguous.

An empty old_string is refused rather than handled. str.count('') returns len+1
and str.replace('') splices between every character, so it is a caller bug that
would otherwise corrupt a file quietly."
```

---

### Task 4: the overlay service

**Files:**
- Create: `backend/src/agent/overlay.py`
- Modify: `backend/src/core/config.py` (add `agent_max_file_bytes`)
- Test: `backend/tests/unit/agent/test_overlay.py`

**Interfaces:**
- Consumes: `Replacement`, `apply_replacements`, `from_dicts`, `to_dicts`,
  `ReplacementError` from Task 3; `AgentFileEdit`, `EDIT_PENDING`, `OP_EDIT`,
  `OP_CREATE` from Task 2; `content_hash`, `get_latest_file_snapshot` from
  `src.file_snapshots.service`.
- Produces:
  - `OverlayError(Exception)`
  - `stage_edit(session, task_id, entry, replacement) -> AgentFileEdit` — appends
    one replacement to the row for `(task_id, path)`, creating it if absent, and
    recomputes `preview_content`
  - `stage_create(session, task_id, project_id, path, content) -> AgentFileEdit`
  - `overlay_content(session, task_id, entry) -> str | None` — the read-through
    used by `read_file` and by the compile resolver
  - `overlay_resolver(session, task_id) -> Callable[[FileEntry], str | None]`
  - `overlay_rows(session, task_id) -> list[AgentFileEdit]`

**`path` means the project-relative path, not the basename.** `AgentFileEdit.path`
holds `chapters/intro.tex`, the same string `project_source_paths` yields for that
entry, and the two must agree exactly — the compile resolver matches staged content
to files by this value, so a disagreement writes one file's staged edit into
another file. A basename would collapse `chapters/intro.tex` and
`appendix/intro.tex` into one row, because `file_entries` has no unique constraint
on `(project_id, parent_id, name)` and a thesis routinely has both. The signatures
above are unchanged by this: every one of them takes the `FileEntry` (or, for
`stage_create`, the path itself), so the path is derived inside this module and no
caller in Tasks 5–7 has to pass it.

- [ ] **Step 1: Write the failing tests**

Create `backend/tests/unit/agent/test_overlay.py`:

```python
"""Staged edits, and the read-through that makes them visible to their own task.

Without the read-through the agent edits a file, reads it back, and sees its own
change missing -- which is worse than an error, because it looks like the edit
silently failed.
"""
from pathlib import Path

import pytest
from sqlmodel import Session, select

from src.agent.models import AgentFileEdit, EDIT_PENDING, OP_CREATE, OP_EDIT
from src.agent.overlay import (
    OverlayError,
    entry_path,
    overlay_content,
    overlay_resolver,
    overlay_rows,
    stage_create,
    stage_edit,
)
from src.agent.replacements import Ambiguous, NoMatch, Replacement
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.service import content_hash, create_file_snapshot


@pytest.fixture()
def fixture(tmp_path: Path):
    """A project with main.tex at 'Hello world', and a queued task."""
    from src.agent.models import AgentTask
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    url = f"sqlite:///{(tmp_path / 'overlay.db').as_posix()}"
    settings = Settings(database_url=url)
    init_db(settings)
    engine = get_engine(settings)

    with Session(engine) as session:
        user = User(name="O", email="ov@example.com",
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
        task = AgentTask(project_id=project.id, user_id=user.id, prompt="p",
                         mode="review", max_iterations=25, max_compiles=20,
                         max_tokens=2_000_000)
        session.add(task)
        session.commit()
        session.refresh(task)
        yield settings, engine, project.id, entry.id, task.id

    _engines.pop(url, None)
    engine.dispose()


class TestStageEdit:
    def test_creates_a_row_and_records_the_base(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            row = stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()

            assert row.op == OP_EDIT
            assert row.status == EDIT_PENDING
            assert row.preview_content == "Goodbye world"
            # The base is what accept re-applies against.
            assert row.base_content_sha256 == content_hash("Hello world")
            assert row.base_snapshot_id is not None

    def test_a_second_edit_appends_and_composes(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            row = stage_edit(session, task_id, entry, Replacement("world", "everyone"))
            session.commit()

            assert len(row.edits) == 2
            assert row.preview_content == "Goodbye everyone"
            # Still one row for the path.
            assert len(overlay_rows(session, task_id)) == 1

    def test_a_second_edit_keeps_the_original_base(self, fixture) -> None:
        # The base is the content the agent first read, not the latest preview,
        # or accept would re-apply against a moving target.
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            first = stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            base = first.base_content_sha256
            second = stage_edit(session, task_id, entry, Replacement("world", "everyone"))
            session.commit()

            assert second.base_content_sha256 == base

    def test_a_replacement_that_does_not_match_the_preview_is_refused(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            with pytest.raises(NoMatch):
                stage_edit(session, task_id, entry, Replacement("absent", "x"))
            session.rollback()

            # Nothing left behind.
            assert overlay_rows(session, task_id) == []

    def test_an_ambiguous_replacement_is_refused(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            create_file_snapshot(session, entry_id, "a b a")
            session.commit()
            with pytest.raises(Ambiguous):
                stage_edit(session, task_id, entry, Replacement("a", "c"))

    def test_content_over_the_ceiling_is_refused(self, fixture) -> None:
        settings, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            huge = "x" * (settings.agent_max_file_bytes + 1)
            with pytest.raises(OverlayError):
                stage_edit(session, task_id, entry, Replacement("Hello world", huge))


class TestStageCreate:
    def test_creates_a_row_with_no_base(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            row = stage_create(session, task_id, project_id, "appendix.tex", "New file.")
            session.commit()

            assert row.op == OP_CREATE
            assert row.preview_content == "New file."
            # Nothing preceded it, so there is nothing to restore to on undo.
            assert row.base_snapshot_id is None
            assert row.base_content_sha256 is None
            assert row.file_entry_id is None

    def test_refuses_a_path_that_already_exists(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            with pytest.raises(OverlayError):
                stage_create(session, task_id, project_id, "main.tex", "clobber")


class TestReadThrough:
    def test_returns_the_overlay_when_one_exists(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()

            assert overlay_content(session, task_id, entry) == "Goodbye world"

    def test_returns_none_when_the_task_has_not_touched_the_file(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            assert overlay_content(session, task_id, entry) is None

    def test_one_task_cannot_see_another_task_overlay(self, fixture) -> None:
        """A finished run's overlay must not leak into the next run.

        The two tasks cannot both be active: the partial unique index of §3.1
        allows one active task per project, so the realistic shape is a
        completed run followed by a new one. An earlier draft of this test gave
        both tasks the default `queued` status, which passed on SQLite only
        because the partial index is Postgres-only -- and would have failed the
        moment it ran against Postgres.
        """
        from src.agent.models import AgentTask, TASK_COMPLETED

        _, engine, project_id, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            first = session.get(AgentTask, task_id)
            first.status = TASK_COMPLETED
            session.add(first)

            other = AgentTask(project_id=project_id, user_id=first.user_id,
                              prompt="p", mode="review", max_iterations=1,
                              max_compiles=1, max_tokens=1000)
            session.add(other)
            session.commit()
            session.refresh(other)

            assert overlay_content(session, other.id, entry) is None

    def test_the_resolver_matches_the_read_through(self, fixture) -> None:
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()

            resolve = overlay_resolver(session, task_id)
            assert resolve(entry) == "Goodbye world"


def _nest(session, project_id: int, folder: str, name: str, content: str):
    """Create project_id:/folder/name holding `content`, and return the entry."""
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


class TestNestedPaths:
    """Two files can share a basename. The overlay must not conflate them.

    `file_entries` has no unique constraint on (project_id, parent_id, name), so
    chapters/intro.tex and appendix/intro.tex both exist in a normal thesis. An
    overlay keyed on the basename gave them one row: an edit staged against one
    was served to the other by the compile resolver, which silently writes the
    wrong text into a real file.
    """

    def test_entry_path_agrees_with_project_source_paths(self, fixture) -> None:
        _, engine, project_id, _, _ = fixture
        with Session(engine) as session:
            from src.projects.models import Project
            from src.shared.project_files import project_source_paths

            entry = _nest(session, project_id, "chapters", "intro.tex", "One.")
            project = session.get(Project, project_id)
            expected = {
                e.id: rel for e, rel in project_source_paths(session, project)
            }

            assert entry_path(session, entry) == "chapters/intro.tex"
            assert entry_path(session, entry) == expected[entry.id]

    def test_same_basename_in_two_folders_stays_two_overlays(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            chapter = _nest(session, project_id, "chapters", "intro.tex", "One.")
            appendix = _nest(session, project_id, "appendix", "intro.tex", "Two.")

            stage_edit(session, task_id, chapter, Replacement("One.", "Edited."))
            session.commit()

            assert overlay_content(session, task_id, chapter) == "Edited."
            # The bug: this returned "Edited." and the compile wrote it to
            # appendix/intro.tex, destroying content nobody asked to change.
            assert overlay_content(session, task_id, appendix) is None

            rows = overlay_rows(session, task_id)
            assert [r.path for r in rows] == ["chapters/intro.tex"]

    def test_both_can_be_staged_independently(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            chapter = _nest(session, project_id, "chapters", "intro.tex", "One.")
            appendix = _nest(session, project_id, "appendix", "intro.tex", "Two.")

            stage_edit(session, task_id, chapter, Replacement("One.", "A."))
            stage_edit(session, task_id, appendix, Replacement("Two.", "B."))
            session.commit()

            assert overlay_content(session, task_id, chapter) == "A."
            assert overlay_content(session, task_id, appendix) == "B."
            assert sorted(r.path for r in overlay_rows(session, task_id)) == [
                "appendix/intro.tex",
                "chapters/intro.tex",
            ]

    def test_the_resolver_serves_nested_files_by_path(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            chapter = _nest(session, project_id, "chapters", "intro.tex", "One.")
            appendix = _nest(session, project_id, "appendix", "intro.tex", "Two.")
            stage_edit(session, task_id, chapter, Replacement("One.", "Edited."))
            session.commit()

            resolve = overlay_resolver(session, task_id)
            assert resolve(chapter) == "Edited."
            assert resolve(appendix) is None


class TestStageCreatePaths:
    def test_a_root_create_is_allowed_when_a_subfolder_has_that_name(
        self, fixture
    ) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            _nest(session, project_id, "chapters", "appendix.tex", "One.")

            # The basename check refused this: a legitimate root-level create was
            # blocked by an unrelated file two folders down.
            row = stage_create(session, task_id, project_id, "appendix.tex", "New.")
            session.commit()

            assert row.op == OP_CREATE
            assert row.path == "appendix.tex"

    def test_refuses_a_nested_path_that_already_exists(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            _nest(session, project_id, "chapters", "intro.tex", "One.")

            # The basename check never refused this, so a create silently
            # overwrote a real file's content at accept time.
            with pytest.raises(OverlayError, match="already exists"):
                stage_create(session, task_id, project_id,
                             "chapters/intro.tex", "clobber")

    def test_stages_a_nested_create(self, fixture) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            row = stage_create(session, task_id, project_id,
                               "chapters/new.tex", "New chapter.")
            session.commit()

            assert row.path == "chapters/new.tex"
            assert row.preview_content == "New chapter."

    @pytest.mark.parametrize(
        "bad",
        ["../escape.tex", "chapters/../../escape.tex", "/abs.tex", "chapters/",
         "", "chapters/latexmkrc"],
    )
    def test_refuses_an_unsafe_path(self, fixture, bad: str) -> None:
        _, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            # `path` comes from the model, so this is a trust boundary. Before,
            # a traversal was only caught at materialise time, by which point it
            # had already been accepted into the project.
            with pytest.raises(OverlayError):
                stage_create(session, task_id, project_id, bad, "x")


class TestAppendRefusal:
    def test_a_refused_second_edit_leaves_the_row_untouched(self, fixture) -> None:
        """A refusal on the append path must not half-update an existing row."""
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            row = stage_edit(session, task_id, entry, Replacement("Hello", "Goodbye"))
            session.commit()
            before_edits = len(row.edits)

            with pytest.raises(NoMatch):
                stage_edit(session, task_id, entry, Replacement("absent", "x"))

            assert row.preview_content == "Goodbye world"
            assert len(row.edits) == before_edits

    def test_an_emptied_file_is_not_a_missing_overlay(self, fixture) -> None:
        """'' and None are different answers: one is empty, one is absent."""
        _, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry, Replacement("Hello world", ""))
            session.commit()

            assert overlay_content(session, task_id, entry) == ""
            assert overlay_content(session, task_id, entry) is not None
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd backend && python -m pytest tests/unit/agent/test_overlay.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'src.agent.overlay'`.

- [ ] **Step 3: Add the setting**

In `backend/src/core/config.py`, add inside `Settings` after the compile
settings:

```python
    # Agent. A staged edit's result has to fit in a file a human will read; this
    # is also the ceiling the overlay refuses rather than truncates.
    agent_max_file_bytes: int = Field(default=1_048_576, alias="AGENT_MAX_FILE_BYTES")
```

- [ ] **Step 4: Write the overlay service**

Create `backend/src/agent/overlay.py`:

```python
"""Reading and writing the overlay.

Staged edits live here and never in the project until someone accepts them,
which is what makes a run abortable at any point with nothing to clean up.
"""
from __future__ import annotations

from collections.abc import Callable

from sqlmodel import Session, select

from src.agent.models import AgentFileEdit, EDIT_PENDING, OP_CREATE, OP_EDIT
from src.agent.replacements import (
    Replacement,
    apply_replacement,
    from_dicts,
    to_dicts,
)
from src.core.config import Settings, get_settings
from src.file_entries.models import FileEntry
from src.file_snapshots.service import content_hash, get_latest_file_snapshot
from src.projects.models import Project
from src.shared.project_files import (
    ProjectFilesError,
    is_executed_by_toolchain,
    project_source_paths,
    safe_component,
)


class OverlayError(Exception):
    """A staged edit cannot be recorded."""


def _row(session: Session, task_id: int, path: str) -> AgentFileEdit | None:
    return session.exec(
        select(AgentFileEdit).where(
            AgentFileEdit.task_id == task_id, AgentFileEdit.path == path
        )
    ).first()


def overlay_rows(session: Session, task_id: int) -> list[AgentFileEdit]:
    return list(
        session.exec(
            select(AgentFileEdit)
            .where(AgentFileEdit.task_id == task_id)
            .order_by(AgentFileEdit.path)
        ).all()
    )


def entry_path(session: Session, entry: FileEntry) -> str:
    """The project-relative path of `entry`, e.g. 'chapters/intro.tex'.

    Must agree with what `project_source_paths` yields for the same entry: the
    compile resolver matches staged content to files by this string, so if the two
    disagree the overlay writes one file's edit into another. `session.get` reads
    the identity map, so walking a parent chain twice in one session is not two
    round trips.
    """
    parts = [entry.name]
    parent_id = entry.parent_id
    while parent_id is not None:
        parent = session.get(FileEntry, parent_id)
        if parent is None:
            break
        parts.append(parent.name)
        parent_id = parent.parent_id
    return "/".join(reversed(parts))


def overlay_content(session: Session, task_id: int, entry: FileEntry) -> str | None:
    """What this task should see for `entry`, or None to use the snapshot.

    Without this, the agent edits a file, reads it back, and sees its own change
    missing -- which looks like a silent failure rather than an error.
    """
    row = _row(session, task_id, entry_path(session, entry))
    return None if row is None else row.preview_content


def overlay_resolver(session: Session, task_id: int) -> Callable[[FileEntry], str | None]:
    """The callable `materialise_project` takes, so a compile sees staged edits."""

    def resolve(entry: FileEntry) -> str | None:
        return overlay_content(session, task_id, entry)

    return resolve


def _check_size(content: str, settings: Settings) -> None:
    size = len(content.encode("utf-8"))
    if size > settings.agent_max_file_bytes:
        raise OverlayError(
            f"The result would be {size} bytes, over the "
            f"{settings.agent_max_file_bytes} byte ceiling for one file."
        )


def stage_edit(
    session: Session,
    task_id: int,
    entry: FileEntry,
    replacement: Replacement,
    settings: Settings | None = None,
) -> AgentFileEdit:
    """Append one replacement to this task's row for `entry`.

    Raises `NoMatch` or `Ambiguous` from the replacement engine, which is the
    point: the caller has to include enough context to be unambiguous, and the
    refusal is what the agent reads and reacts to.
    """
    settings = settings or get_settings()

    if entry.file_url:
        raise OverlayError(
            f"{entry.name!r} is an uploaded asset, not editable text."
        )
    if is_executed_by_toolchain(entry.name):
        raise OverlayError(
            f"{entry.name!r} is run by the LaTeX toolchain rather than typeset."
        )

    path = entry_path(session, entry)
    row = _row(session, task_id, path)

    if row is None:
        snapshot = get_latest_file_snapshot(session, entry.id)
        base_content = "" if snapshot is None else snapshot.content
        # Apply before writing anything, so a refusal leaves no row behind.
        preview = apply_replacement(base_content, replacement)
        _check_size(preview, settings)
        row = AgentFileEdit(
            task_id=task_id,
            file_entry_id=entry.id,
            path=path,
            op=OP_EDIT,
            edits=to_dicts([replacement]),
            preview_content=preview,
            base_snapshot_id=None if snapshot is None else snapshot.id,
            base_content_sha256=content_hash(base_content),
            status=EDIT_PENDING,
        )
        session.add(row)
        return row

    # The base stays what the agent first read. Moving it to the latest preview
    # would make accept re-apply against a target that keeps shifting.
    preview = apply_replacement(row.preview_content, replacement)
    _check_size(preview, settings)
    row.edits = to_dicts([*from_dicts(row.edits or []), replacement])
    row.preview_content = preview
    session.add(row)
    return row


def stage_create(
    session: Session,
    task_id: int,
    project_id: int,
    path: str,
    content: str,
    settings: Settings | None = None,
) -> AgentFileEdit:
    """Stage a new file.

    Refuses a path that already exists: that is an edit, and allowing it here
    would let a whole-document overwrite arrive looking like a create.
    """
    settings = settings or get_settings()

    # `path` arrives from the model, so it is validated here rather than at
    # materialise time: safe_component rejects traversal and separators per
    # segment, and rejects the toolchain-executed names on any segment.
    if not path or path.startswith("/") or path.endswith("/"):
        raise OverlayError(f"{path!r} is not a project-relative file path.")
    try:
        for segment in path.split("/"):
            safe_component(segment)
    except ProjectFilesError as exc:
        raise OverlayError(str(exc)) from exc
    _check_size(content, settings)

    # Compare against real project-relative paths. `FileEntry.name == path` would
    # match a basename living in any folder, so a legitimate root-level create got
    # refused because an unrelated chapters/appendix.tex existed, and a nested
    # create was never refused at all.
    project = session.get(Project, project_id)
    if project is None:
        raise OverlayError("The project this edit targets no longer exists.")
    if path in {rel_path for _, rel_path in project_source_paths(session, project)}:
        raise OverlayError(f"{path!r} already exists; edit it instead of creating it.")

    if _row(session, task_id, path) is not None:
        raise OverlayError(f"{path!r} is already staged by this task.")

    row = AgentFileEdit(
        task_id=task_id,
        file_entry_id=None,
        path=path,
        op=OP_CREATE,
        edits=None,
        content=content,
        preview_content=content,
        base_snapshot_id=None,
        base_content_sha256=None,
        status=EDIT_PENDING,
    )
    session.add(row)
    return row
```

- [ ] **Step 5: Run them to verify they pass**

Run: `cd backend && python -m pytest tests/unit/agent -q`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add backend/src/agent/overlay.py backend/src/core/config.py \
        backend/tests/unit/agent/test_overlay.py
git commit -m "Stage agent edits in the overlay, with read-through" -m "An edit is appended to one row per (task, path) and the preview is recomputed,
so the operations compose in the order the agent produced them. The base stays
whatever the agent first read rather than following the preview, because accept
re-applies against the base and a moving target would defeat that.

The read-through is not a convenience. Without it the agent edits a file, reads
it back and sees its own change missing, which looks like a silent failure
rather than an error.

Refusals happen before anything is written, so a rejected edit leaves no row
behind. Uploaded assets, toolchain-executed names, and a create over an existing
path are all refused here rather than left to the scope section."
```

---

### Task 5: accept

**Files:**
- Create: `backend/src/agent/schemas.py`
- Create: `backend/src/agent/apply.py`
- Test: `backend/tests/unit/agent/test_apply.py`

**Interfaces:**
- Consumes: everything from Tasks 2–4; `create_file_snapshot`, `content_hash`,
  `get_latest_file_snapshot`, `commit_snapshot` from `src.file_snapshots.service`;
  `create_file_entry` is **not**
  used — a created file is inserted directly, because `create_file_entry` takes a
  `User` and does its own commit.
- Produces:
  - `AppliedFile(path: str, status: str, snapshot_id: int | None, differs_from_preview: bool, reason: str | None)` in `schemas.py`
  - `accept_task(session, task, paths: list[str] | None = None, settings=None) -> list[AppliedFile]`

- [ ] **Step 1: Write the failing tests**

Create `backend/tests/unit/agent/test_apply.py`:

```python
"""Accept: re-apply the replacements to current content.

The design this replaces compared version numbers and aborted the whole accept
on any mismatch. That is the shape that kept a shipped editor's edit tool broken
for sixteen months, and its dominant trigger was not concurrent users but the
product's own saves. Re-applying makes a human edit elsewhere in the same file a
non-event, which is the behaviour these tests pin down.
"""
from pathlib import Path

import pytest
from sqlmodel import Session, select

from src.agent.apply import accept_task
from src.agent.models import (
    AgentFileEdit,
    AgentTask,
    EDIT_APPLIED,
    EDIT_CONFLICTED,
    EDIT_PENDING,
    TASK_AWAITING_REVIEW,
)
from src.agent.overlay import stage_create, stage_edit
from src.agent.replacements import Replacement
from src.core.config import Settings
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.models import FileSnapshot
from src.file_snapshots.service import create_file_snapshot, get_latest_file_snapshot


# Stops at 9 deliberately. With range(1, 11) the string "paragraph 1" is a
# prefix of "paragraph 10", so it appears twice, `stage_edit` raises Ambiguous
# during setup, and the tests never reach `accept_task` at all.
LONG = "\n".join(f"paragraph {n}" for n in range(1, 10))


@pytest.fixture()
def fx(tmp_path: Path):
    from src.auth.models import User
    from src.auth.utils import hash_password
    from src.projects.models import Project

    url = f"sqlite:///{(tmp_path / 'apply.db').as_posix()}"
    settings = Settings(database_url=url)
    init_db(settings)
    engine = get_engine(settings)
    with Session(engine) as s:
        user = User(name="O", email="ap@example.com",
                    password_hash=hash_password("password123"))
        s.add(user); s.commit(); s.refresh(user)
        project = Project(name="P", user_id=user.id)
        s.add(project); s.commit(); s.refresh(project)
        entry = FileEntry(project_id=project.id, name="main.tex", type="file")
        s.add(entry); s.commit(); s.refresh(entry)
        create_file_snapshot(s, entry.id, LONG)
        task = AgentTask(project_id=project.id, user_id=user.id, prompt="p",
                         mode="review", status=TASK_AWAITING_REVIEW,
                         max_iterations=25, max_compiles=20, max_tokens=2_000_000)
        s.add(task); s.commit(); s.refresh(task)
        yield settings, engine, project.id, entry.id, task.id
    _engines.pop(url, None)
    engine.dispose()


def _stage(session, task_id, entry_id, old, new):
    entry = session.get(FileEntry, entry_id)
    stage_edit(session, task_id, entry, Replacement(old, new))
    session.commit()


class TestCleanAccept:
    def test_writes_a_snapshot_matching_the_preview(self, fx) -> None:
        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert [r.status for r in results] == [EDIT_APPLIED]
            assert results[0].differs_from_preview is False
            latest = get_latest_file_snapshot(s, entry_id)
            assert "PARAGRAPH ONE" in latest.content
            assert latest.version == 2
            row = s.exec(select(AgentFileEdit)).first()
            assert row.status == EDIT_APPLIED
            assert row.applied_snapshot_id == latest.id


class TestHumanEditElsewhere:
    def test_applies_and_flags_that_it_differs_from_the_preview(self, fx) -> None:
        # The behaviour that makes the whole design work: a human changing a
        # different part of the same file is not a conflict.
        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            create_file_snapshot(s, entry_id, LONG.replace("paragraph 9", "HUMAN EDIT"))
            s.commit()
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert results[0].status == EDIT_APPLIED
            assert results[0].differs_from_preview is True
            latest = get_latest_file_snapshot(s, entry_id)
            assert "PARAGRAPH ONE" in latest.content
            assert "HUMAN EDIT" in latest.content


class TestConflicts:
    def test_a_vanished_region_conflicts_and_writes_nothing(self, fx) -> None:
        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            create_file_snapshot(s, entry_id, LONG.replace("paragraph 1", "REWRITTEN"))
            s.commit()
            before = get_latest_file_snapshot(s, entry_id).version
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert results[0].status == EDIT_CONFLICTED
            assert results[0].reason is not None
            assert get_latest_file_snapshot(s, entry_id).version == before

    def test_a_now_ambiguous_region_conflicts(self, fx) -> None:
        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            create_file_snapshot(s, entry_id, LONG + "\nparagraph 1")
            s.commit()
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert results[0].status == EDIT_CONFLICTED


class TestPerFile:
    def test_one_conflict_does_not_sink_the_others(self, fx) -> None:
        _, engine, project_id, entry_id, task_id = fx
        with Session(engine) as s:
            other = FileEntry(project_id=project_id, name="ch2.tex", type="file")
            s.add(other); s.commit(); s.refresh(other)
            create_file_snapshot(s, other.id, "chapter two")
            s.commit()

            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            stage_edit(s, task_id, other, Replacement("two", "TWO"))
            s.commit()
            # Break only main.tex.
            create_file_snapshot(s, entry_id, LONG.replace("paragraph 1", "GONE"))
            s.commit()
            task = s.get(AgentTask, task_id)

            results = {r.path: r.status for r in accept_task(s, task)}

            assert results == {"main.tex": EDIT_CONFLICTED, "ch2.tex": EDIT_APPLIED}
            assert "TWO" in get_latest_file_snapshot(s, other.id).content

    def test_accepting_a_subset_leaves_the_rest_pending(self, fx) -> None:
        _, engine, project_id, entry_id, task_id = fx
        with Session(engine) as s:
            other = FileEntry(project_id=project_id, name="ch2.tex", type="file")
            s.add(other); s.commit(); s.refresh(other)
            create_file_snapshot(s, other.id, "chapter two")
            s.commit()
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            stage_edit(s, task_id, other, Replacement("two", "TWO"))
            s.commit()
            task = s.get(AgentTask, task_id)

            accept_task(s, task, paths=["ch2.tex"])

            rows = {r.path: r.status for r in s.exec(select(AgentFileEdit)).all()}
            assert rows == {"main.tex": EDIT_PENDING, "ch2.tex": EDIT_APPLIED}


class TestCreate:
    def test_a_created_file_gets_an_entry_and_a_snapshot(self, fx) -> None:
        _, engine, project_id, _, task_id = fx
        with Session(engine) as s:
            stage_create(s, task_id, project_id, "appendix.tex", "New appendix.")
            s.commit()
            task = s.get(AgentTask, task_id)

            results = accept_task(s, task)

            assert results[0].status == EDIT_APPLIED
            entry = s.exec(
                select(FileEntry).where(FileEntry.name == "appendix.tex")
            ).first()
            assert entry is not None
            assert get_latest_file_snapshot(s, entry.id).content == "New appendix."


class TestProjectCeiling:
    def test_refuses_to_exceed_the_project_byte_ceiling(self, fx) -> None:
        settings, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "x" * 2048)
            task = s.get(AgentTask, task_id)
            tiny = Settings(database_url=settings.database_url,
                            PROJECT_MAX_BYTES=10)
            before = get_latest_file_snapshot(s, entry_id).version

            results = accept_task(s, task, settings=tiny)

            assert results[0].status == EDIT_CONFLICTED
            assert "ceiling" in (results[0].reason or "").lower()
            assert get_latest_file_snapshot(s, entry_id).version == before


class TestAtomicWithinTheSubset:
    def test_nothing_persists_when_a_later_write_fails(self, fx, monkeypatch) -> None:
        """A9. One transaction over the chosen subset.

        This guards a regression rather than proving SQLAlchemy works. The
        natural "fix" when debugging accept is to commit inside the loop, and
        that would make a half-applied run reachable with nothing noticing --
        which is the one state the overlay design exists to make unreachable.
        """
        from src.agent import apply as apply_module

        _, engine, project_id, entry_id, task_id = fx
        with Session(engine) as s:
            other = FileEntry(project_id=project_id, name="ch2.tex", type="file")
            s.add(other); s.commit(); s.refresh(other)
            create_file_snapshot(s, other.id, "chapter two")
            s.commit()
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            stage_edit(s, task_id, other, Replacement("two", "TWO"))
            s.commit()
            before = {r.id for r in s.exec(select(FileSnapshot)).all()}
            task = s.get(AgentTask, task_id)

            # accept_task orders by path, so ch2.tex is written first and
            # main.tex is the one that blows up.
            calls = {"n": 0}
            real = apply_module.create_file_snapshot

            def explode(session, file_id, content):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("simulated failure on the second write")
                return real(session, file_id, content)

            monkeypatch.setattr(apply_module, "create_file_snapshot", explode)

            with pytest.raises(RuntimeError):
                accept_task(s, task)
            s.rollback()

            after = {r.id for r in s.exec(select(FileSnapshot)).all()}
            assert after == before, "a partial accept reached the database"
            rows = {r.path: r.status for r in s.exec(select(AgentFileEdit)).all()}
            assert rows == {"main.tex": EDIT_PENDING, "ch2.tex": EDIT_PENDING}


class TestAppendOnly:
    def test_accept_never_mutates_or_deletes_a_snapshot(self, fx) -> None:
        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            before = [(r.id, r.version, r.content)
                      for r in s.exec(select(FileSnapshot)).all()]
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            accept_task(s, task)

            after = [(r.id, r.version, r.content)
                     for r in s.exec(select(FileSnapshot)).all()]
            # Every original row is still there, byte for byte.
            assert before == after[: len(before)]
            assert len(after) == len(before) + 1
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd backend && python -m pytest tests/unit/agent/test_apply.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'src.agent.apply'`.

- [ ] **Step 3: Write the schemas**

Create `backend/src/agent/schemas.py`:

```python
from pydantic import BaseModel


class AppliedFile(BaseModel):
    """What happened to one overlay row during accept."""

    path: str
    status: str
    snapshot_id: int | None = None
    # True when the file moved under the agent but the replacements still
    # applied, so the result is not what the reviewer saw.
    differs_from_preview: bool = False
    # Why it conflicted, in one sentence the user can act on.
    reason: str | None = None
```

- [ ] **Step 4: Write accept**

Create `backend/src/agent/apply.py`:

```python
"""Accept, reject and undo: the transaction boundaries.

Accept re-applies an overlay row's replacements to the file's *current* content
rather than comparing version numbers. A replacement that still matches uniquely
is unambiguous however the rest of the file moved, so a human editing a
different paragraph is not a conflict -- which is the single behaviour that
makes staged agent edits usable on a document someone else is also working on.
"""
from __future__ import annotations

from sqlmodel import Session, select

from src.agent.models import (
    AgentFileEdit,
    AgentTask,
    EDIT_APPLIED,
    EDIT_CONFLICTED,
    EDIT_PENDING,
    OP_CREATE,
)
from src.agent.replacements import ReplacementError, apply_replacements, from_dicts
from src.agent.schemas import AppliedFile
from src.core.config import Settings, get_settings
from src.file_entries.models import FileEntry
from src.file_snapshots.service import (
    content_hash,
    create_file_snapshot,
    get_latest_file_snapshot,
)
from src.shared.project_files import project_source_paths


def _project_bytes(session: Session, project_id: int) -> int:
    """The project's current size in UTF-8 bytes.

    Must measure the same quantity the accept loop credits back as
    `existing_bytes`, or the delta is nonsense and compounds across rows. An
    uploaded asset has no snapshot, so its bytes come from `size_bytes`; a text
    entry has snapshots, so it must NOT use `size_bytes` -- that field is
    client-supplied for any type == "file" and can disagree with reality.

    Deliberately not `project_size_bytes`: that one counts characters, not UTF-8
    bytes, and the two are not interchangeable for a ceiling.
    """
    from src.projects.models import Project

    project = session.get(Project, project_id)
    total = 0
    for entry, _ in project_source_paths(session, project):
        if entry.size_bytes:
            total += entry.size_bytes
            continue
        snapshot = get_latest_file_snapshot(session, entry.id)
        if snapshot is not None:
            total += len(snapshot.content.encode("utf-8"))
    return total


def _resolve(session: Session, row: AgentFileEdit) -> tuple[str, bool]:
    """The content to write, and whether it differs from what was reviewed.

    Raises ReplacementError when the file moved in a way that makes the staged
    edit ambiguous or impossible -- which is a conflict, not a failure.
    """
    if row.op == OP_CREATE:
        return row.content or "", False

    entry = session.get(FileEntry, row.file_entry_id)
    if entry is None:
        raise ReplacementError("The file this edit targets no longer exists.")

    snapshot = get_latest_file_snapshot(session, entry.id)
    current = "" if snapshot is None else snapshot.content

    if row.base_content_sha256 == content_hash(current):
        # Nothing moved: the preview is exactly what gets written.
        return row.preview_content, False

    # Something moved. Re-apply; a unique match is still unambiguous.
    applied = apply_replacements(current, from_dicts(row.edits or []))
    return applied, applied != row.preview_content


def _source_paths(session: Session, project_id: int) -> list[tuple[FileEntry, str]]:
    from src.projects.models import Project

    project = session.get(Project, project_id)
    return [] if project is None else project_source_paths(session, project)


def _folder_id(
    session: Session, project_id: int, parent_id: int | None, name: str
) -> int:
    """The id of folder `name` under `parent_id`, created if it is missing.

    An overlay row stores a project-relative path, but a FileEntry stores one
    name plus a parent. Flattening "chapters/new.tex" into the name would leave
    a separator in it, and `project_source_paths` refuses a name like that for
    the whole project -- so every later compile breaks, not just this file.
    """
    folder = session.exec(
        select(FileEntry).where(
            FileEntry.project_id == project_id,
            FileEntry.parent_id == parent_id,
            FileEntry.name == name,
            FileEntry.type == "folder",
        )
    ).first()
    if folder is None:
        folder = FileEntry(
            project_id=project_id, parent_id=parent_id, name=name, type="folder"
        )
        session.add(folder)
        session.flush()
    return folder.id


def accept_task(
    session: Session,
    task: AgentTask,
    paths: list[str] | None = None,
    settings: Settings | None = None,
) -> list[AppliedFile]:
    """Apply the named overlay rows, or every pending one.

    Per file, so one conflict does not force discarding a whole reviewed run --
    which was the most expensive recovery path in the earlier design. Within the
    chosen subset it is one transaction, so partial application is unreachable.
    """
    settings = settings or get_settings()

    statement = select(AgentFileEdit).where(
        AgentFileEdit.task_id == task.id,
        AgentFileEdit.status == EDIT_PENDING,
    )
    if paths is not None:
        statement = statement.where(AgentFileEdit.path.in_(paths))
    rows = list(session.exec(statement.order_by(AgentFileEdit.path)).all())

    results: list[AppliedFile] = []
    projected = _project_bytes(session, task.project_id)

    for row in rows:
        try:
            content, differs = _resolve(session, row)
        except ReplacementError as exc:
            row.status = EDIT_CONFLICTED
            session.add(row)
            results.append(AppliedFile(path=row.path, status=EDIT_CONFLICTED,
                                       reason=str(exc)))
            continue

        # Re-check a create against the project. `stage_create` refused a path
        # that already existed, but the human can add that file while the run
        # waits for review, and there is no unique constraint on
        # (project_id, parent_id, name) -- two entries sharing one path make the
        # materialiser write whichever it reaches last, so the human's file loses.
        if row.op == OP_CREATE and row.path in {
            rel_path for _, rel_path in _source_paths(session, task.project_id)
        }:
            row.status = EDIT_CONFLICTED
            session.add(row)
            results.append(AppliedFile(
                path=row.path, status=EDIT_CONFLICTED,
                reason=f"{row.path!r} now exists; it was created while you reviewed.",
            ))
            continue

        # Branch on `op`, not on a null file_entry_id: an edit row whose target
        # was deleted mid-run has already conflicted in `_resolve`, and must
        # never fall through to the create path and be resurrected as a new file.
        entry = None if row.op == OP_CREATE else session.get(FileEntry, row.file_entry_id)
        existing_bytes = 0
        if entry is not None:
            snapshot = get_latest_file_snapshot(session, entry.id)
            if snapshot is not None:
                existing_bytes = len(snapshot.content.encode("utf-8"))
        projected_after = projected - existing_bytes + len(content.encode("utf-8"))

        if projected_after > settings.project_max_bytes:
            row.status = EDIT_CONFLICTED
            session.add(row)
            results.append(AppliedFile(
                path=row.path, status=EDIT_CONFLICTED,
                reason=(
                    f"Applying this would take the project to {projected_after} "
                    f"bytes, over the {settings.project_max_bytes} byte ceiling."
                ),
            ))
            continue

        if entry is None:
            *folders, name = row.path.split("/")
            parent_id = None
            for folder in folders:
                parent_id = _folder_id(session, task.project_id, parent_id, folder)
            entry = FileEntry(
                project_id=task.project_id, parent_id=parent_id, name=name,
                type="file",
                mime_type="text/x-tex" if name.endswith(".tex") else "text/plain",
            )
            session.add(entry)
            session.flush()
            row.file_entry_id = entry.id

        snapshot = create_file_snapshot(session, entry.id, content)
        session.flush()

        row.status = EDIT_APPLIED
        row.applied_snapshot_id = snapshot.id
        session.add(row)
        projected = projected_after

        results.append(AppliedFile(
            path=row.path, status=EDIT_APPLIED, snapshot_id=snapshot.id,
            differs_from_preview=differs,
        ))

    # Not session.commit(): two savers can plan the same version number, and
    # the unique index on (file_id, version) is what stops the second landing.
    # This turns that rejection into a 409 the client can act on.
    commit_snapshot(session)
    return results
```

- [ ] **Step 5: Run them to verify they pass**

Run: `cd backend && python -m pytest tests/unit/agent -q`
Expected: PASS.

- [ ] **Step 6: Run the whole suite**

Run: `cd backend && python -m pytest -q`
Expected: PASS, no existing test changed.

- [ ] **Step 7: Commit**

```bash
git add backend/src/agent/apply.py backend/src/agent/schemas.py \
        backend/tests/unit/agent/test_apply.py
git commit -m "Accept staged edits by re-applying them to current content" -m "The alternative was comparing a recorded version against the current one and
aborting the whole accept on any mismatch. That is the design that kept a
shipped editor's edit tool broken for sixteen months, and its dominant trigger
was not concurrent users but the product's own saves -- which this project has
too, in 605fcc7 and b71e722.

Re-applying the replacements makes a human edit elsewhere in the same file a
non-event: a match that is still unique is unambiguous whatever else moved. Only
a vanished or newly ambiguous region is a conflict, and a conflict writes
nothing.

Per file, so one conflict does not force discarding a whole reviewed run, which
was the most expensive recovery in the earlier design. Within the chosen subset
it is one transaction, so partial application is unreachable.

The project byte ceiling is charged as a delta across the batch, so accepting
several rows cannot creep past it one row at a time."
```

---

### Task 6: reject and undo

**Files:**
- Modify: `backend/src/agent/apply.py`
- Test: `backend/tests/unit/agent/test_apply.py`

**Interfaces:**
- Consumes: Task 5's `accept_task` and `AppliedFile`.
- Produces:
  - `reject_task(session, task, paths: list[str] | None = None) -> list[AppliedFile]`
  - `UndoError(Exception)`
  - `undo_available(session, task) -> bool`
  - `undo_task(session, task) -> list[AppliedFile]`

- [ ] **Step 1: Write the failing tests**

Append to `backend/tests/unit/agent/test_apply.py`:

```python
class TestReject:
    def test_marks_rows_rejected_and_leaves_the_project_untouched(self, fx) -> None:
        from src.agent.apply import reject_task
        from src.agent.models import EDIT_REJECTED

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            before = [(r.id, r.content) for r in s.exec(select(FileSnapshot)).all()]
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)

            results = reject_task(s, task)

            assert [r.status for r in results] == [EDIT_REJECTED]
            after = [(r.id, r.content) for r in s.exec(select(FileSnapshot)).all()]
            assert before == after


class TestUndo:
    def test_restores_content_by_writing_a_new_snapshot(self, fx) -> None:
        from src.agent.apply import undo_task

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            accept_task(s, task)
            accepted_version = get_latest_file_snapshot(s, entry_id).version

            undo_task(s, task)

            latest = get_latest_file_snapshot(s, entry_id)
            assert latest.content == LONG
            # A new row, not a resurrected one.
            assert latest.version == accepted_version + 1

    def test_undo_deletes_a_created_file(self, fx) -> None:
        from src.agent.apply import undo_task

        _, engine, project_id, _, task_id = fx
        with Session(engine) as s:
            stage_create(s, task_id, project_id, "appendix.tex", "New appendix.")
            s.commit()
            task = s.get(AgentTask, task_id)
            accept_task(s, task)

            undo_task(s, task)

            assert s.exec(
                select(FileEntry).where(FileEntry.name == "appendix.tex")
            ).first() is None

    def test_undo_is_refused_when_the_file_moved_after_accept(self, fx) -> None:
        from src.agent.apply import UndoError, undo_task

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            accept_task(s, task)
            # A human edits afterwards; undoing now would discard their work.
            create_file_snapshot(s, entry_id, "theirs")
            s.commit()
            before = get_latest_file_snapshot(s, entry_id).version

            with pytest.raises(UndoError):
                undo_task(s, task)

            assert get_latest_file_snapshot(s, entry_id).version == before

    def test_availability_is_rechecked_inside_the_transaction(self, fx) -> None:
        # The version undo was offered under can move while the user looks at
        # the button, so the check has to be where the write is.
        from src.agent.apply import UndoError, undo_available, undo_task

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            accept_task(s, task)
            assert undo_available(s, task) is True

            create_file_snapshot(s, entry_id, "theirs")
            s.commit()

            with pytest.raises(UndoError):
                undo_task(s, task)

    def test_undo_never_deletes_a_snapshot(self, fx) -> None:
        from src.agent.apply import undo_task

        _, engine, _, entry_id, task_id = fx
        with Session(engine) as s:
            _stage(s, task_id, entry_id, "paragraph 1", "PARAGRAPH ONE")
            task = s.get(AgentTask, task_id)
            accept_task(s, task)
            before_ids = {r.id for r in s.exec(select(FileSnapshot)).all()}

            undo_task(s, task)

            after_ids = {r.id for r in s.exec(select(FileSnapshot)).all()}
            assert before_ids <= after_ids
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cd backend && python -m pytest tests/unit/agent/test_apply.py -k "Reject or Undo" -q`
Expected: FAIL — `ImportError: cannot import name 'reject_task'`.

- [ ] **Step 3: Write reject and undo**

Append to `backend/src/agent/apply.py`, and add `EDIT_REJECTED` and
`TASK_REJECTED`, `TASK_COMPLETED` to the imports from `src.agent.models`.

**`task.status` is this task's responsibility, and the imports above are what
settles it.** `accept_task` deliberately leaves it alone, but `awaiting_review`
is in `TASK_ACTIVE_STATUSES` and `agent_tasks` carries a partial unique index
allowing a project only ONE active task -- so a run left in review holds the
slot and the user can never submit another. Every terminal path has to call
`_settle`, and a path that only imports the constants without using them leaves
the project permanently wedged.

```python
class UndoError(Exception):
    """An accepted run cannot be undone safely."""


def _settle(session: Session, task: AgentTask, status: str) -> None:
    """End the run once no row is still waiting on a decision.

    A row still pending means the review genuinely is not over -- accepting one
    file of three is not the end of the run -- so only an empty pending set
    settles it. Accepting every row settles the task even when all of them
    conflicted: nothing is left to decide, and the slot has to be released.
    """
    pending = session.exec(
        select(AgentFileEdit.id).where(
            AgentFileEdit.task_id == task.id,
            AgentFileEdit.status == EDIT_PENDING,
        )
    ).first()
    if pending is not None:
        return

    task.status = status
    task.finished_at = utc_now()
    session.add(task)


def reject_task(
    session: Session,
    task: AgentTask,
    paths: list[str] | None = None,
) -> list[AppliedFile]:
    """Discard staged edits. The project is untouched, because it always was."""
    statement = select(AgentFileEdit).where(
        AgentFileEdit.task_id == task.id,
        AgentFileEdit.status == EDIT_PENDING,
    )
    if paths is not None:
        statement = statement.where(AgentFileEdit.path.in_(paths))

    results: list[AppliedFile] = []
    for row in session.exec(statement.order_by(AgentFileEdit.path)).all():
        row.status = EDIT_REJECTED
        session.add(row)
        results.append(AppliedFile(path=row.path, status=EDIT_REJECTED))

    session.commit()
    return results


def _applied_rows(session: Session, task: AgentTask) -> list[AgentFileEdit]:
    return list(
        session.exec(
            select(AgentFileEdit).where(
                AgentFileEdit.task_id == task.id,
                AgentFileEdit.status == EDIT_APPLIED,
            )
        ).all()
    )


def undo_available(session: Session, task: AgentTask) -> bool:
    """True while every snapshot this run wrote is still the latest for its file.

    Advisory only -- `undo_task` re-checks. This exists so the UI can hide a
    button that would fail.
    """
    for row in _applied_rows(session, task):
        if row.file_entry_id is None:
            continue
        latest = get_latest_file_snapshot(session, row.file_entry_id)
        if latest is None or latest.id != row.applied_snapshot_id:
            return False
    return True


def undo_task(session: Session, task: AgentTask) -> list[AppliedFile]:
    """Revert an accepted run by writing new restoring snapshots.

    Nothing is deleted or mutated, so the history shows what actually happened
    and the undo is itself undoable (ADR 0007). A file the run *created* is the
    exception: no content preceded it, so its entry is removed.

    The availability check is repeated here, inside the write, because the
    version it was offered under can move while the user looks at the button.
    """
    rows = _applied_rows(session, task)

    for row in rows:
        if row.file_entry_id is None:
            continue
        latest = get_latest_file_snapshot(session, row.file_entry_id)
        if latest is None or latest.id != row.applied_snapshot_id:
            raise UndoError(
                f"{row.path!r} has changed since this run was accepted. "
                "Undoing now would discard that work; use version history instead."
            )

    results: list[AppliedFile] = []
    for row in rows:
        if row.op == OP_CREATE:
            entry = session.get(FileEntry, row.file_entry_id)
            if entry is not None:
                session.delete(entry)
            results.append(AppliedFile(path=row.path, status="undone"))
            continue

        previous = session.exec(
            select(FileSnapshot)
            .where(
                FileSnapshot.file_id == row.file_entry_id,
                FileSnapshot.id != row.applied_snapshot_id,
            )
            .order_by(FileSnapshot.version.desc(), FileSnapshot.id.desc())
        ).first()
        restored = "" if previous is None else previous.content
        snapshot = create_file_snapshot(session, row.file_entry_id, restored)
        session.flush()
        results.append(AppliedFile(path=row.path, status="undone",
                                   snapshot_id=snapshot.id))

    # Not session.commit(): two savers can plan the same version number, and
    # the unique index on (file_id, version) is what stops the second landing.
    # This turns that rejection into a 409 the client can act on.
    commit_snapshot(session)
    return results
```

Add to the imports at the top of `apply.py`:

```python
from src.agent.models import EDIT_REJECTED
from src.file_snapshots.models import FileSnapshot
```

- [ ] **Step 4: Run them to verify they pass**

Run: `cd backend && python -m pytest tests/unit/agent -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/src/agent/apply.py backend/tests/unit/agent/test_apply.py
git commit -m "Add reject and undo for an agent run" -m "Reject is cheap because the project was never touched -- that is the whole
reason staged edits live in an overlay.

Undo writes new restoring snapshots rather than deleting anything, so the
snapshot table stays append-only (ADR 0007), the history shows what actually
happened instead of pretending the run never did, and the undo is itself
undoable. A file the run created is the exception: nothing preceded it, so the
entry goes.

The availability check runs twice on purpose. undo_available lets the UI hide a
button that would fail; undo_task repeats it inside the write, because the
version it was offered under can move while the user is looking at the button."
```

---

### Task 7: the Gate 1 end-to-end proof

**Files:**
- Create: `backend/tests/integration/compiles/test_overlay_compile.py`
- Create: `docs/superpowers/plans/2026-11-29-agent-phase-1-gate-evidence.md`

**Interfaces:**
- Consumes: everything above.
- Produces: nothing other modules use. This task's output is *evidence*.

- [ ] **Step 1: Write the end-to-end test (A1 and A2)**

Create `backend/tests/integration/compiles/test_overlay_compile.py`:

```python
"""Gate 1, A1 and A2: staged edits reach the PDF, and leak nowhere else.

This is the acceptance test for Phase 1 as a whole. Everything else in this
phase is a unit test; this is the one that proves the pieces compose -- an
overlay row, a resolver, a real compile, and a PDF whose text came from an edit
that is not in the project.

Marked `docker` because it shells out to a real container.
"""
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
from src.db.session import get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.service import create_file_snapshot, get_latest_file_snapshot

pytestmark = pytest.mark.skipif(
    shutil.which("docker") is None, reason="needs docker to compile"
)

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
    engine.dispose()


def _compile(settings: Settings, work_dir: Path) -> Path:
    script = Path(settings.compile_script)
    subprocess.run(
        [str(script), "--work", str(work_dir), "--root", "main.tex", "--deadline", "120"],
        check=True, capture_output=True, timeout=300,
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
```

- [ ] **Step 2: Run it**

Run: `cd backend && LUMEN_SECOPT= python -m pytest tests/integration/compiles/test_overlay_compile.py -v`
Expected: 2 PASS. `LUMEN_SECOPT=` is needed only on a Snap-installed Docker,
where `no-new-privileges` breaks `exec` — see `compile/compile.sh`.

If it fails with "Could not find file 'main.tex'", the bind mount came up
empty: that is the Snap `/tmp` behaviour, and the fixture already puts the work
directory under `$HOME` to avoid it. Check nothing overrode
`compile_work_dir`.

- [ ] **Step 3: Walk the gate checklist and record the evidence**

Create `docs/superpowers/plans/2026-11-29-agent-phase-1-gate-evidence.md` with
one row per acceptance test A1–A16, each either the test that proves it or the
command that was run and its output. Any row without evidence means the gate is
not met and Phase 2 does not start.

```markdown
# Phase 1 gate evidence

| | Acceptance test | Proven by | Result |
|---|---|---|---|
| A1 | Staged edits reach the PDF | `test_a1_staged_edits_reach_the_pdf...` | |
| A2 | Compile outside the task unaffected | `test_a2_a_compile_outside_the_task...` | |
| A3 | Replacements compose in order | `test_a_second_edit_appends_and_composes` | |
| A4 | Ambiguous/absent refused at write | `test_a_replacement_that_does_not_match...`, `test_an_ambiguous_replacement_is_refused` | |
| A5 | Clean accept matches the preview | `test_writes_a_snapshot_matching_the_preview` | |
| A6 | Human edit elsewhere is not a conflict | `test_applies_and_flags_that_it_differs...` | |
| A7 | Same-region edit conflicts, writes nothing | `test_a_vanished_region_conflicts...` | |
| A8 | Per-file accept survives one conflict | `test_one_conflict_does_not_sink_the_others` | |
| A9 | Atomic within the subset | `test_nothing_persists_when_a_later_write_fails` | |
| A10 | Project ceiling refused | `test_refuses_to_exceed_the_project_byte_ceiling` | |
| A11 | Reject leaves no trace | `test_marks_rows_rejected_and_leaves...` | |
| A12 | Undo restores by writing new rows | `test_restores_content_by_writing_a_new_snapshot`, `test_undo_never_deletes_a_snapshot` | |
| A13 | Undo deletes a created file | `test_undo_deletes_a_created_file` | |
| A14 | Undo refused when the file moved | `test_undo_is_refused_when...`, `test_availability_is_rechecked...` | |
| A15 | Suites green | `python -m pytest`, `compile/verify.sh` | |
| A16 | No model, no key, no network | `grep -rn "anthropic\|httpx\|requests" backend/src/agent/` → empty; suite passes with the key unset | |
```

- [ ] **Step 4: Run the two suite commands and the A16 check**

```bash
cd backend && env -u ANTHROPIC_API_KEY python -m pytest -q
cd ../compile && TMPDIR="$HOME" LUMEN_SECOPT= ./verify.sh | tail -3
grep -rn "anthropic\|httpx\|requests" ../backend/src/agent/ || echo "A16: no provider or network imports"
```

Expected: pytest passes; `verify.sh` reports `failed 0`; the grep prints the
A16 line.

- [ ] **Step 5: Commit**

```bash
git add backend/tests/integration/compiles/test_overlay_compile.py \
        docs/superpowers/plans/2026-11-29-agent-phase-1-gate-evidence.md
git commit -m "Prove Phase 1 end to end and record the gate evidence" -m "Everything else in this phase is a unit test. This is the one that proves the
pieces compose: an overlay row, a resolver, a real container compile, and a PDF
whose text came from an edit that is not in the project -- while the project's
own snapshot is unchanged and a compile outside the task still reads the
original.

The work directory is under \$HOME rather than /tmp deliberately. A
Snap-confined Docker mounts /tmp binds empty, and the test would then pass
against a document that never compiled, which is worse than failing.

The evidence table is the gate. A row without evidence means Phase 2 does not
start."
```

---

## Self-Review

**Spec coverage.** Phase 1 covers spec §3 (all three tables), §4.1
(`content_resolver`), the `edit_file`/`write_file` refusal table from §4 as it
applies to staging, and §9 in full (re-apply policy, per-file accept, read-set
left to Phase 2 where `read_file` records it, project ceiling, undo with the
in-transaction re-check). Deliberately **not** in this phase and tracked to
later ones: the nine tools (§4, Phase 2), the graph and brakes (§5, §8, Phase
3), DBOS and the sweeper (§6.1, §7, Phase 4), the API and panel (§11, §13,
Phase 5). `agent_steps` is created here but not written to until Phase 3, which
is why Task 2 only tests its constraint.

**Placeholders.** None. Every step has runnable commands or complete code. The
one judgement call left to the implementer is the `mime_type` for a created
file in Task 5, which the code sets rather than describes.

**Type consistency.** `Replacement`, `apply_replacement`, `apply_replacements`,
`from_dicts`, `to_dicts`, `NoMatch`, `Ambiguous`, `ReplacementError` are
defined in Task 3 and used with those names in Tasks 4–6. `AppliedFile` is
defined in Task 5 and returned by `reject_task` and `undo_task` in Task 6.
`stage_edit`, `stage_create`, `overlay_resolver`, `overlay_rows`,
`overlay_content` are defined in Task 4 and used in Tasks 5–7.
`content_hash` comes from `src.file_snapshots.service`, where it already
exists. `EDIT_*`, `TASK_*`, `OP_*` constants are defined in Task 2.

**No known gaps.** A9 (atomicity within a subset) is proven by fault
injection in `test_nothing_persists_when_a_later_write_fails`. An earlier draft
of this plan left it to code review on the grounds that the property is really
SQLAlchemy's. That reasoning was wrong about what the test is for: its value is
as a regression guard, because the natural "fix" when debugging accept is to
commit inside the loop, and that would make a half-applied run reachable with
nothing noticing.
