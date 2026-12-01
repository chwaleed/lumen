"""The sweep: three jobs, no DBOS, all of it on SQLite.

Fixtures are built here rather than imported because pytest conftest scoping is
per-directory -- `tests/unit/agent/tools/conftest.py` and
`tests/unit/agent/graph/conftest.py` are invisible from this module. The shape
is `test_apply.py`'s: a file-backed engine through `init_db`, popped from
`_engines` on teardown, carrying its own `Settings` so a test can shorten a
retention window without a process-wide monkeypatch.
"""
from __future__ import annotations

import ast
import inspect
from datetime import timedelta
from pathlib import Path

import pytest
from sqlmodel import Session, select

from src.agent import sweeper
from src.agent.models import (
    EDIT_APPLIED,
    EDIT_PENDING,
    EDIT_REJECTED,
    TASK_AWAITING_REVIEW,
    TASK_CANCELLED,
    TASK_COMPLETED,
    TASK_FAILED,
    TASK_QUEUED,
    TASK_REJECTED,
    TASK_RUNNING,
    AgentFileEdit,
    AgentStep,
    AgentTask,
)
from src.agent.sweeper import (
    expire_reviews,
    prune_step_payloads,
    stranded_tasks,
    sweep,
)
from src.core.config import Settings
from src.core.security import ensure_utc, utc_now
from src.db.session import _engines, get_engine, init_db
from src.file_entries.models import FileEntry
from src.file_snapshots.models import FileSnapshot
from src.file_snapshots.service import create_file_snapshot, get_latest_file_snapshot
from src.projects.models import Project

BODY = "\n".join(f"line {n}" for n in range(1, 10))


@pytest.fixture()
def fx(tmp_path: Path):
    from src.auth.models import User
    from src.auth.utils import hash_password

    url = f"sqlite:///{(tmp_path / 'sweeper.db').as_posix()}"
    settings = Settings(database_url=url)
    init_db(settings)
    engine = get_engine(settings)
    with Session(engine) as s:
        user = User(name="S", email="sweep@example.com",
                    password_hash=hash_password("password123"))
        s.add(user); s.commit(); s.refresh(user)
        project = Project(name="P", user_id=user.id)
        s.add(project); s.commit(); s.refresh(project)
        entry = FileEntry(project_id=project.id, name="main.tex", type="file")
        s.add(entry); s.commit(); s.refresh(entry)
        create_file_snapshot(s, entry.id, BODY)
        s.commit()
        yield settings, engine, user.id, project.id, entry.id
    _engines.pop(url, None)
    engine.dispose()


def make_task(session, user_id, project_id, *, status, **kw) -> AgentTask:
    task = AgentTask(project_id=project_id, user_id=user_id, prompt="p",
                     mode="review", status=status, max_iterations=25,
                     max_compiles=20, max_tokens=2_000_000, **kw)
    session.add(task); session.commit(); session.refresh(task)
    return task


def make_edit(session, task_id, entry_id, *, status=EDIT_PENDING, path="main.tex") -> AgentFileEdit:
    edit = AgentFileEdit(task_id=task_id, file_entry_id=entry_id, path=path,
                         op="edit", edits=[{"old_string": "line 1",
                                            "new_string": "LINE ONE",
                                            "replace_all": False}],
                         preview_content=BODY.replace("line 1", "LINE ONE"),
                         status=status)
    session.add(edit); session.commit(); session.refresh(edit)
    return edit


def make_step(session, task_id, *, seq=1, created_at=None) -> AgentStep:
    step = AgentStep(
        task_id=task_id, seq=seq, node="act", iteration=1,
        tool_name="read_file", tool_args_sha256="a" * 64, result_sha256="b" * 64,
        tool_input={"path": "main.tex"}, tool_output={"content": BODY},
        message="read the file", input_tokens=11, cache_creation_tokens=22,
        cache_read_tokens=33, output_tokens=44, cost_microdollars=555,
        duration_ms=666, error=None,
        **({"created_at": created_at} if created_at else {}),
    )
    session.add(step); session.commit(); session.refresh(step)
    return step


# ---------------------------------------------------------------------------
# D6, D7, D8 -- expiring abandoned reviews.
# ---------------------------------------------------------------------------


class TestExpireReviews:
    def test_rejects_a_review_past_its_ttl(self, fx) -> None:
        """D6. The project's one active slot comes back."""
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                             finished_at=utc_now() - timedelta(hours=100),
                             review_expires_at=utc_now() - timedelta(hours=1))
            edit = make_edit(s, task.id, eid)

            assert expire_reviews(s, settings) == 1
            s.commit()

            s.refresh(task); s.refresh(edit)
            assert task.status == TASK_REJECTED
            assert "expired" in task.halt_reason
            assert task.finished_at is not None
            assert edit.status == EDIT_REJECTED

    def test_stamps_finished_at_when_the_row_has_none(self, fx) -> None:
        # `finalise` stamps it on the way into awaiting_review, but a run killed
        # between the status write and the stamp would hold the slot with
        # finished_at NULL, and a terminal task without one is indistinguishable
        # from a crashed one.
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                             review_expires_at=utc_now() - timedelta(hours=1))

            expire_reviews(s, settings)
            s.commit()

            s.refresh(task)
            assert task.finished_at is not None

    def test_leaves_a_review_inside_its_ttl_alone(self, fx) -> None:
        """D7. The common case, and the one a too-eager WHERE breaks."""
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                             review_expires_at=utc_now() + timedelta(hours=71))
            edit = make_edit(s, task.id, eid)

            assert expire_reviews(s, settings) == 0
            s.commit()

            s.refresh(task); s.refresh(edit)
            assert task.status == TASK_AWAITING_REVIEW
            assert task.halt_reason is None
            assert edit.status == EDIT_PENDING

    def test_leaves_a_review_with_no_expiry_alone(self, fx) -> None:
        # NULL is not "infinitely old". A row that predates the stamp is a bug
        # to find, not a run to reject behind the user's back.
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                             review_expires_at=None)

            assert expire_reviews(s, settings) == 0
            s.commit()

            s.refresh(task)
            assert task.status == TASK_AWAITING_REVIEW

    def test_leaves_a_running_task_with_a_stale_expiry_alone(self, fx) -> None:
        # Only `awaiting_review` holds a review. Keying on the timestamp alone
        # would reject a live run -- and its overlay with it. The second
        # assertion is the one that matters: the subselect driving the overlay
        # UPDATE needs the status filter as much as the task UPDATE does, and
        # `finalise` deliberately leaves a cancelled run's edits pending, so
        # pending rows under a non-review task are a state that really occurs.
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_RUNNING,
                             review_expires_at=utc_now() - timedelta(hours=1))
            edit = make_edit(s, task.id, eid)

            assert expire_reviews(s, settings) == 0
            s.commit()

            s.refresh(task); s.refresh(edit)
            assert task.status == TASK_RUNNING
            assert edit.status == EDIT_PENDING

    def test_only_pending_overlay_rows_are_rejected(self, fx) -> None:
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                             review_expires_at=utc_now() - timedelta(hours=1))
            pending = make_edit(s, task.id, eid, path="main.tex")
            applied = make_edit(s, task.id, eid, path="other.tex",
                                status=EDIT_APPLIED)

            expire_reviews(s, settings)
            s.commit()

            s.refresh(pending); s.refresh(applied)
            assert pending.status == EDIT_REJECTED
            assert applied.status == EDIT_APPLIED

    def test_another_tasks_overlay_is_untouched(self, fx) -> None:
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            expired = make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                                review_expires_at=utc_now() - timedelta(hours=1))
            live = make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                             review_expires_at=utc_now() + timedelta(hours=1))
            mine = make_edit(s, expired.id, eid)
            theirs = make_edit(s, live.id, eid)

            expire_reviews(s, settings)
            s.commit()

            s.refresh(mine); s.refresh(theirs)
            assert mine.status == EDIT_REJECTED
            assert theirs.status == EDIT_PENDING

    def test_expiry_never_auto_accepts(self, fx) -> None:
        """D8. Rejecting discards an overlay and changes nothing."""
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                             review_expires_at=utc_now() - timedelta(hours=1))
            make_edit(s, task.id, eid)
            before = get_latest_file_snapshot(s, eid)
            before_id, before_version, before_content = (
                before.id, before.version, before.content)

            sweep(s, settings)
            s.commit()

            snapshots = list(s.exec(select(FileSnapshot).where(
                FileSnapshot.file_id == eid)))
            assert len(snapshots) == 1
            assert (snapshots[0].id, snapshots[0].version, snapshots[0].content) == (
                before_id, before_version, before_content)
            assert "LINE ONE" not in snapshots[0].content


# ---------------------------------------------------------------------------
# D9, D10 -- pruning step payloads.
# ---------------------------------------------------------------------------

KEPT_COLUMNS = ("node", "iteration", "tool_name", "tool_args_sha256",
                "result_sha256", "input_tokens", "cache_creation_tokens",
                "cache_read_tokens", "output_tokens", "cost_microdollars",
                "duration_ms", "created_at", "seq")


class TestPruneStepPayloads:
    def test_nulls_the_bulk_and_keeps_the_row(self, fx) -> None:
        """D9. A redaction, not a delete."""
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_COMPLETED,
                             finished_at=utc_now() - timedelta(days=31))
            step = make_step(s, task.id)
            before = {c: getattr(step, c) for c in KEPT_COLUMNS}

            assert prune_step_payloads(s, settings) == 1
            s.commit()

            s.refresh(step)
            assert step.tool_input is None
            assert step.tool_output is None
            assert step.message is None
            assert {c: getattr(step, c) for c in KEPT_COLUMNS} == before

    def test_the_json_columns_hold_sql_null_not_the_string_null(self, fx) -> None:
        # The ORM reads JSON 'null' back as None, so a prune that writes Python
        # None looks right from here and leaves four bytes and a row that
        # `IS NOT NULL` keeps matching. Checked at the driver.
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_COMPLETED,
                             finished_at=utc_now() - timedelta(days=31))
            make_step(s, task.id)

            prune_step_payloads(s, settings)
            s.commit()

            raw = s.connection().exec_driver_sql(
                "SELECT tool_input, tool_output, message FROM agent_steps"
            ).all()
            assert raw == [(None, None, None)]

    @pytest.mark.parametrize("status", [TASK_REJECTED, TASK_FAILED, TASK_CANCELLED])
    def test_prunes_every_terminal_status(self, fx, status) -> None:
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=status,
                             finished_at=utc_now() - timedelta(days=31))
            step = make_step(s, task.id)

            assert prune_step_payloads(s, settings) == 1
            s.commit()

            s.refresh(step)
            assert step.tool_output is None

    def test_spares_a_non_terminal_task(self, fx) -> None:
        """D10, first half. `awaiting_review` is active, however old it looks."""
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                             finished_at=utc_now() - timedelta(days=400),
                             review_expires_at=utc_now() + timedelta(hours=1))
            step = make_step(s, task.id)

            assert prune_step_payloads(s, settings) == 0
            s.commit()

            s.refresh(step)
            assert step.tool_input == {"path": "main.tex"}
            assert step.tool_output == {"content": BODY}
            assert step.message == "read the file"

    def test_spares_a_terminal_task_inside_retention(self, fx) -> None:
        """D10, second half. Dropping the age condition is silent."""
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_COMPLETED,
                             finished_at=utc_now() - timedelta(days=29))
            step = make_step(s, task.id)

            assert prune_step_payloads(s, settings) == 0
            s.commit()

            s.refresh(step)
            assert step.tool_output == {"content": BODY}

    def test_honours_the_configured_retention_window(self, fx) -> None:
        settings, engine, uid, pid, eid = fx
        tight = Settings(database_url=settings.database_url,
                         AGENT_STEP_PAYLOAD_RETENTION_DAYS=1)
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_COMPLETED,
                             finished_at=utc_now() - timedelta(days=2))
            step = make_step(s, task.id)

            assert prune_step_payloads(s, settings) == 0
            assert prune_step_payloads(s, tight) == 1
            s.commit()

            s.refresh(step)
            assert step.tool_output is None

    def test_spares_another_tasks_steps(self, fx) -> None:
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            old = make_task(s, uid, pid, status=TASK_COMPLETED,
                            finished_at=utc_now() - timedelta(days=31))
            recent = make_task(s, uid, pid, status=TASK_COMPLETED,
                               finished_at=utc_now() - timedelta(days=1))
            old_step = make_step(s, old.id)
            recent_step = make_step(s, recent.id)

            assert prune_step_payloads(s, settings) == 1
            s.commit()

            s.refresh(old_step); s.refresh(recent_step)
            assert old_step.message is None
            assert recent_step.message == "read the file"


# ---------------------------------------------------------------------------
# Re-enqueuing stranded runs -- identification only. Task 4 owns the enqueue.
# ---------------------------------------------------------------------------


class TestStrandedTasks:
    def test_finds_queued_and_running_tasks(self, fx) -> None:
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            queued = make_task(s, uid, pid, status=TASK_QUEUED)
            running = make_task(s, uid, pid, status=TASK_RUNNING)

            assert stranded_tasks(s, settings) == sorted([queued.id, running.id])

    def test_skips_awaiting_review(self, fx) -> None:
        # Non-terminal, but waiting on a human rather than on a worker. Handing
        # it back to the queue would restart a run the user is reading.
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                      review_expires_at=utc_now() + timedelta(hours=1))

            assert stranded_tasks(s, settings) == []

    @pytest.mark.parametrize(
        "status", [TASK_COMPLETED, TASK_REJECTED, TASK_FAILED, TASK_CANCELLED])
    def test_skips_terminal_tasks(self, fx, status) -> None:
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            make_task(s, uid, pid, status=status, finished_at=utc_now())

            assert stranded_tasks(s, settings) == []

    def test_a_version_mismatch_is_not_a_reason_to_skip(self, fx) -> None:
        # §7.0's third move: version matching protects a replay contract this
        # design does not honour, so a mismatch is harmless.
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_RUNNING,
                             workflow_id="wf-1", workflow_version="ancient")

            assert stranded_tasks(s, settings) == [task.id]


# ---------------------------------------------------------------------------
# D12, D13 -- the whole sweep.
# ---------------------------------------------------------------------------


def snapshot_db(session) -> dict:
    """Every column of every row the sweep could touch."""
    def rows(model):
        return [
            {c.name: getattr(r, c.name) for c in model.__table__.columns}
            for r in session.exec(select(model).order_by(model.id))
        ]
    return {"tasks": rows(AgentTask), "steps": rows(AgentStep),
            "edits": rows(AgentFileEdit), "snapshots": rows(FileSnapshot)}


class TestSweep:
    def test_reports_what_each_job_did(self, fx) -> None:
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            expired = make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                                review_expires_at=utc_now() - timedelta(hours=1))
            make_edit(s, expired.id, eid)
            old = make_task(s, uid, pid, status=TASK_COMPLETED,
                            finished_at=utc_now() - timedelta(days=31))
            make_step(s, old.id)
            queued = make_task(s, uid, pid, status=TASK_QUEUED)

            result = sweep(s, settings)

            assert result == {"reviews_expired": 1, "steps_pruned": 1,
                              "stranded": [queued.id]}

    def test_is_idempotent(self, fx) -> None:
        """D12. Twice changes nothing the second time."""
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            expired = make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                                review_expires_at=utc_now() - timedelta(hours=1))
            make_edit(s, expired.id, eid)
            old = make_task(s, uid, pid, status=TASK_COMPLETED,
                            finished_at=utc_now() - timedelta(days=31))
            make_step(s, old.id)
            live = make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                             review_expires_at=utc_now() + timedelta(hours=1))
            make_edit(s, live.id, eid, path="live.tex")
            make_task(s, uid, pid, status=TASK_QUEUED)

            first = sweep(s, settings)
            s.commit()
            after_first = snapshot_db(s)

            second = sweep(s, settings)
            s.commit()

            assert second == {"reviews_expired": 0, "steps_pruned": 0,
                              "stranded": first["stranded"]}
            assert snapshot_db(s) == after_first

    def test_expiry_does_not_fight_the_pruner(self, fx) -> None:
        # One sweep, and a review that expires inside it is terminal but far
        # too young to prune, whatever its steps' age.
        settings, engine, uid, pid, eid = fx
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                             review_expires_at=utc_now() - timedelta(hours=1))
            step = make_step(s, task.id)

            sweep(s, settings)
            s.commit()

            s.refresh(task); s.refresh(step)
            assert task.status == TASK_REJECTED
            assert step.message == "read the file"


class TestNoReadModifyWrite:
    """D13. Asserted structurally, because concurrency is hard to test directly.

    A sweep that loads a row, decides in Python and writes it back can lose an
    update when two workers run it at once. Every write here is a bounded
    `UPDATE ... WHERE`, which cannot. `stranded_tasks` reads -- that is the one
    legitimate exception, and it is a pure SELECT that writes nothing.
    """

    @staticmethod
    def tree() -> ast.Module:
        return ast.parse(inspect.getsource(sweeper))

    def test_the_module_never_mutates_an_orm_instance(self) -> None:
        banned = {"add", "add_all", "merge", "get", "delete", "refresh"}
        used = {
            node.func.attr
            for node in ast.walk(self.tree())
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        assert used & banned == set()

    def test_the_module_has_no_loops(self) -> None:
        # A loop over loaded rows is the shape this forbids. The counts come
        # back from `rowcount`, so none is needed.
        loops = [n for n in ast.walk(self.tree())
                 if isinstance(n, (ast.For, ast.While, ast.comprehension))]
        assert loops == []

    def test_every_write_is_an_update_statement(self) -> None:
        # `session.execute(...)` is only ever handed an `update(...)`.
        calls = [
            node for node in ast.walk(self.tree())
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
        ]
        assert calls, "expected the sweep to issue statements through execute()"
        for call in calls:
            root = call.args[0]
            while isinstance(root, ast.Call) and isinstance(root.func, ast.Attribute):
                root = root.func.value          # unwind .where(...).values(...)
            assert isinstance(root, ast.Call) and isinstance(root.func, ast.Name)
            assert root.func.id in {"update", "delete"}


class TestNoDbosImport:
    def test_the_sweeper_does_not_import_dbos(self) -> None:
        # The sweep is the bulk of this phase's logic and the part that must
        # stay provable on SQLite; a `dbos` import would drag Postgres in.
        imported = set()
        for node in ast.walk(ast.parse(inspect.getsource(sweeper))):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert "dbos" not in imported
        assert not hasattr(sweeper, "DBOS")


class TestTimestamps:
    def test_now_is_injectable_so_the_two_jobs_agree(self, fx) -> None:
        settings, engine, uid, pid, eid = fx
        fixed = utc_now() - timedelta(days=10)
        with Session(engine) as s:
            task = make_task(s, uid, pid, status=TASK_AWAITING_REVIEW,
                             review_expires_at=fixed - timedelta(hours=1))

            expire_reviews(s, settings, now=fixed)
            s.commit()

            s.refresh(task)
            assert ensure_utc(task.finished_at) == fixed
