"""E1-E10: the nine agent routes, through the real app on SQLite.

No Postgres and no DBOS. `src.agent.service._enqueue` is patched to a recorder,
which is both how E1 asserts the queue handoff happened and why the default
test run does not need a launched DBOS -- the API process has none in the
deployment the docs describe.

Accept, reject and undo are asserted by BEHAVIOUR rather than by mocking: the
snapshot changes, or it does not. They are Phase 1's functions, and a mock
would only prove this file called something.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from src.agent.models import (
    EDIT_PENDING,
    TASK_AWAITING_REVIEW,
    TASK_COMPLETED,
    AgentFileEdit,
    AgentQuickEdit,
    AgentStep,
    AgentTask,
)
from src.agent.tools.base import ToolContext
from src.agent.tools.files import read_file
from src.agent.tools.writes import edit_file
from src.auth.models import User
from src.compiles.models import STATUS_CANCELLED, STATUS_RUNNING, CompileJob
from src.core.config import get_settings
from src.core.security import utc_now
from src.db.session import _engines, get_engine
from src.file_entries.models import FileEntry
from src.file_snapshots.service import (
    content_hash,
    create_file_snapshot,
    get_latest_file_snapshot,
)
from src.main import create_app
from tests.unit.agent.graph.conftest import StubModel, stub_response

BODY ="\n".join(f"line {n}" for n in range(1, 10))
EDITED = BODY.replace("line 1", "LINE ONE")


@pytest.fixture()
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The app, plus the list of (task_id, user_id) pairs submit enqueued."""
    database_url = f"sqlite:///{(tmp_path / 'agent-api.db').as_posix()}"
    monkeypatch.setenv("POSTGRES_CONNECTION_STRING", database_url)
    monkeypatch.setenv("SENTRY_DSN", "")
    monkeypatch.setenv("S3_BUCKET_NAME", "test-bucket")
    monkeypatch.setenv("S3_REGION", "us-east-1")
    monkeypatch.setenv("COMPILE_OUTPUT_DIR", str(tmp_path / "out"))
    get_settings.cache_clear()

    from src.agent import service

    enqueued: list[tuple[int, int]] = []
    monkeypatch.setattr(
        service, "_enqueue", lambda task: enqueued.append((task.id, task.user_id))
    )

    with TestClient(create_app(init_db_on_startup=True)) as client:
        yield client, enqueued

    engine = _engines.pop(database_url, None)
    if engine is not None:
        engine.dispose()
    get_settings.cache_clear()


@contextmanager
def db():
    """A session on the same database the app is using."""
    with Session(get_engine(get_settings())) as session:
        yield session


def auth(client: TestClient, email: str) -> dict[str, str]:
    client.post("/auth/signup", json={"name": "U", "email": email, "password": "password123"})
    response = client.post("/auth/login", json={"email": email, "password": "password123"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['data']['access_token']}"}


def new_project(client: TestClient, headers: dict[str, str], name: str = "P") -> int:
    response = client.post(
        "/projects", json={"name": name, "template_id": "blank"}, headers=headers
    )
    assert response.status_code in (200, 201), response.text
    return response.json()["data"]["id"]


def user_id(email: str) -> int:
    with db() as session:
        return session.exec(select(User.id).where(User.email == email)).one()


def submit(client: TestClient, headers: dict[str, str], project_id: int, **body):
    payload = {"prompt": "tighten chapter one", "mode": "review", **body}
    return client.post(
        f"/projects/{project_id}/agent/tasks", json=payload, headers=headers
    )


def spend(uid: int, project_id: int, cost: int, *, age=None) -> None:
    """A finished run that cost `cost`, charged to this user's 24h window."""
    with db() as session:
        session.add(AgentTask(
            project_id=project_id, user_id=uid, prompt="p", mode="review",
            status=TASK_COMPLETED, max_iterations=25, max_compiles=20,
            max_tokens=2_000_000, cost_microdollars=cost,
            finished_at=utc_now(),
            **({"created_at": utc_now() - age} if age else {}),
        ))
        session.commit()


def seed_file(project_id: int, name: str = "main.tex", body: str = BODY) -> int:
    with db() as session:
        entry = FileEntry(project_id=project_id, name=name, type="file")
        session.add(entry)
        session.commit()
        session.refresh(entry)
        create_file_snapshot(session, entry.id, body)
        session.commit()
        return entry.id


def stage_edit(task_id: int, entry_id: int, *, path: str = "main.tex",
               old: str = "line 1", new: str = "LINE ONE", base: str = BODY) -> int:
    """An overlay row of the shape `stage_edit` writes, without the agent."""
    with db() as session:
        row = AgentFileEdit(
            task_id=task_id, file_entry_id=entry_id, path=path, op="edit",
            edits=[{"old_string": old, "new_string": new, "replace_all": False}],
            preview_content=base.replace(old, new),
            base_content_sha256=content_hash(base),
            status=EDIT_PENDING,
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        return row.id


def set_status(task_id: int, status: str) -> None:
    with db() as session:
        task = session.get(AgentTask, task_id)
        task.status = status
        session.add(task)
        session.commit()


def write(entry_id: int, body: str) -> None:
    with db() as session:
        create_file_snapshot(session, entry_id, body)
        session.commit()


def latest(entry_id: int) -> str:
    with db() as session:
        return get_latest_file_snapshot(session, entry_id).content


def tool_ctx(task_id: int) -> ToolContext:
    """What the graph hands a tool, against the database the app is using.

    So a test can stage through `edit_file` and `read_file` themselves. The
    drift tests need the real tools: the hashes `read_file` records are the
    thing under test, and a hand-built step row can record a hash the tool
    would never have written.
    """
    settings = get_settings()
    engine = get_engine(settings)
    with db() as session:
        task = session.get(AgentTask, task_id)
        return ToolContext(
            task_id=task.id, project_id=task.project_id, user_id=task.user_id,
            session_factory=lambda: Session(engine), settings=settings,
        )


def agent_run(client: TestClient, headers: dict[str, str],
              project_id: int) -> tuple[int, int]:
    """A queued task and the project's own main.tex holding BODY.

    `reviewable`'s honest sibling: it stages nothing, leaving the caller to do
    it through the tools and set the status afterwards. It writes to the
    template's `main.tex` rather than adding one, which `seed_file` does: the
    tools resolve a path through the project tree, so a second entry of the
    same name is not the file they would find.
    """
    task_id = submit(client, headers, project_id).json()["data"]["id"]
    with db() as session:
        entry_id = session.exec(
            select(FileEntry.id).where(
                FileEntry.project_id == project_id, FileEntry.name == "main.tex"
            )
        ).one()
    write(entry_id, BODY)
    return task_id, entry_id


def reviewable(client: TestClient, headers: dict[str, str], project_id: int) -> tuple[int, int]:
    """A task waiting for review with one pending edit to main.tex."""
    task_id = submit(client, headers, project_id).json()["data"]["id"]
    entry_id = seed_file(project_id)
    stage_edit(task_id, entry_id)
    set_status(task_id, TASK_AWAITING_REVIEW)
    return task_id, entry_id


# ---------------------------------------------------------------------------
# E1, E2 -- submit.
# ---------------------------------------------------------------------------


class TestSubmit:
    def test_returns_the_task_and_enqueues_it(self, api) -> None:
        """E1."""
        client, enqueued = api
        headers = auth(client, "submit@example.com")
        project_id = new_project(client, headers)

        response = submit(client, headers, project_id)

        assert response.status_code == 201, response.text
        body = response.json()
        assert body["success"] is True
        data = body["data"]
        assert data["status"] == "queued"
        assert data["mode"] == "review"
        assert data["prompt"] == "tighten chapter one"
        # Ceilings snapshotted onto the row, `max_tokens` already clamped to
        # what the daily cap buys rather than the 2M per-run default.
        assert data["max_iterations"] == 25
        assert data["max_compiles"] == 20
        assert data["max_tokens"] == 200_000
        assert data["tokens_used"] == 0
        # Absent, not zero. A user never sees what a run cost, and hiding the
        # panel's tile while still shipping the figure would leave it one
        # devtools tab away. `costly` is the whole of what the client is told.
        assert "cost_microdollars" not in data
        assert data["costly"] is False
        assert data["undo_available"] is False
        assert enqueued == [(data["id"], user_id("submit@example.com"))]

    def test_mode_defaults_to_review(self, api) -> None:
        client, _ = api
        headers = auth(client, "default-mode@example.com")
        project_id = new_project(client, headers)

        response = client.post(
            f"/projects/{project_id}/agent/tasks",
            json={"prompt": "do the thing"},
            headers=headers,
        )

        assert response.status_code == 201, response.text
        assert response.json()["data"]["mode"] == "review"

    def test_model_defaults_to_opus(self, api) -> None:
        """A submit that names no model is the behaviour every submit had."""
        client, _ = api
        headers = auth(client, "default-model@example.com")
        project_id = new_project(client, headers)

        response = client.post(
            f"/projects/{project_id}/agent/tasks",
            json={"prompt": "do the thing"},
            headers=headers,
        )

        assert response.status_code == 201, response.text
        assert response.json()["data"]["model"] == "claude-opus-5"

    def test_the_chosen_model_is_stored_on_the_row_and_echoed_back(self, api) -> None:
        """The row, not the settings: review happens later, and the panel has
        to be able to say which model answered a message it is re-rendering."""
        client, _ = api
        headers = auth(client, "chosen-model@example.com")
        project_id = new_project(client, headers)

        response = submit(client, headers, project_id, model="claude-haiku-4-5")

        assert response.status_code == 201, response.text
        assert response.json()["data"]["model"] == "claude-haiku-4-5"
        with db() as session:
            task = session.get(AgentTask, response.json()["data"]["id"])
            assert task.model == "claude-haiku-4-5"

    def test_a_model_we_do_not_price_is_a_422(self, api) -> None:
        """The trust boundary. An unpriced model would spend against a cap
        computed at someone else's rates."""
        client, _ = api
        headers = auth(client, "bogus-model@example.com")
        project_id = new_project(client, headers)

        response = submit(client, headers, project_id, model="gpt-9")

        assert response.status_code == 422, response.text

    def test_an_empty_prompt_is_a_422(self, api) -> None:
        client, _ = api
        headers = auth(client, "blank@example.com")
        project_id = new_project(client, headers)

        assert submit(client, headers, project_id, prompt="   ").status_code == 422

    def test_a_second_submit_while_one_is_queued_is_409(self, api) -> None:
        """E2."""
        client, _ = api
        headers = auth(client, "second@example.com")
        project_id = new_project(client, headers)
        assert submit(client, headers, project_id).status_code == 201

        response = submit(client, headers, project_id)

        assert response.status_code == 409, response.text
        assert response.json()["success"] is False

    def test_awaiting_review_counts_as_active(self, api) -> None:
        """E2's point: review holds the project's one active slot."""
        client, _ = api
        headers = auth(client, "review-slot@example.com")
        project_id = new_project(client, headers)
        task_id = submit(client, headers, project_id).json()["data"]["id"]
        set_status(task_id, TASK_AWAITING_REVIEW)

        assert submit(client, headers, project_id).status_code == 409

    def test_a_finished_run_frees_the_slot(self, api) -> None:
        client, _ = api
        headers = auth(client, "freed@example.com")
        project_id = new_project(client, headers)
        task_id = submit(client, headers, project_id).json()["data"]["id"]
        set_status(task_id, TASK_COMPLETED)

        assert submit(client, headers, project_id).status_code == 201

    def test_another_project_of_the_same_user_is_not_blocked(self, api) -> None:
        """The lock is per project, which is exactly why the cap is per user."""
        client, _ = api
        headers = auth(client, "two-projects@example.com")
        first = new_project(client, headers, "first")
        second = new_project(client, headers, "second")
        assert submit(client, headers, first).status_code == 201

        assert submit(client, headers, second).status_code == 201


# ---------------------------------------------------------------------------
# E4, E5, E6 -- the spend cap at submit.
# ---------------------------------------------------------------------------


class TestBudgetAtSubmit:
    def test_the_cap_clamps_max_tokens(self, api) -> None:
        """E4. (5_000_000 - 4_000_000) // 25 = 40_000."""
        client, _ = api
        headers = auth(client, "clamped@example.com")
        project_id = new_project(client, headers)
        spend(user_id("clamped@example.com"), project_id, 4_000_000)

        response = submit(client, headers, project_id)

        assert response.status_code == 201, response.text
        assert response.json()["data"]["max_tokens"] == 40_000

    def test_auto_mode_does_not_buy_its_way_past_the_cap(self, api) -> None:
        """No mode bypasses the ceiling. Auto skips the HUMAN gate only.

        Worth pinning rather than assuming: `mode` now changes what
        `finalise` does with the overlay, and the obvious next mistake is to
        let it change what submit does with the budget. It must not -- a
        ceiling is a spend limit, not a review one.
        """
        client, enqueued = api
        headers = auth(client, "autobroke@example.com")
        project_id = new_project(client, headers)
        spend(user_id("autobroke@example.com"), project_id, 4_950_000)

        response = submit(client, headers, project_id, mode="auto")

        assert response.status_code == 429, response.text
        assert enqueued == []

    def test_an_auto_run_is_clamped_like_any_other(self, api) -> None:
        # The clamp is arithmetic on spend, so the mode must not appear in it.
        client, _enqueued = api
        headers = auth(client, "autoclamp@example.com")
        project_id = new_project(client, headers)
        spend(user_id("autoclamp@example.com"), project_id, 4_000_000)

        response = submit(client, headers, project_id, mode="auto")

        assert response.status_code == 201, response.text
        assert response.json()["data"]["max_tokens"] == 40_000

    def test_submit_is_429_below_the_token_floor(self, api) -> None:
        """E5. A quota, not a validation error, and not a four-token run."""
        client, enqueued = api
        headers = auth(client, "broke@example.com")
        project_id = new_project(client, headers)
        spend(user_id("broke@example.com"), project_id, 4_950_000)

        response = submit(client, headers, project_id)

        assert response.status_code == 429, response.text
        assert response.json()["success"] is False
        assert enqueued == []
        # No row was created, so the project's slot is still free -- only the
        # finished run that spent the budget is there.
        assert [row["status"] for row in client.get(
            f"/projects/{project_id}/agent/tasks", headers=headers
        ).json()["data"]] == ["completed"]

    def test_spend_outside_the_window_does_not_count(self, api) -> None:
        """E6, at the route rather than in the service."""
        client, _ = api
        headers = auth(client, "yesterday@example.com")
        project_id = new_project(client, headers)
        spend(user_id("yesterday@example.com"), project_id, 4_950_000,
              age=timedelta(hours=25))

        response = submit(client, headers, project_id)

        assert response.status_code == 201, response.text
        assert response.json()["data"]["max_tokens"] == 200_000

    def test_the_cap_is_per_user_not_per_project(self, api) -> None:
        """Spend on one project clamps a run on another: §6.1's whole point."""
        client, _ = api
        headers = auth(client, "walker@example.com")
        first = new_project(client, headers, "first")
        second = new_project(client, headers, "second")
        spend(user_id("walker@example.com"), first, 4_000_000)

        response = submit(client, headers, second)

        assert response.json()["data"]["max_tokens"] == 40_000

    def test_another_users_spend_does_not_clamp_this_one(self, api) -> None:
        client, _ = api
        theirs = auth(client, "theirs@example.com")
        their_project = new_project(client, theirs, "theirs")
        spend(user_id("theirs@example.com"), their_project, 4_950_000)
        mine = auth(client, "mine@example.com")
        my_project = new_project(client, mine, "mine")

        response = submit(client, mine, my_project)

        assert response.status_code == 201, response.text
        assert response.json()["data"]["max_tokens"] == 200_000


# ---------------------------------------------------------------------------
# E3 -- ADR 0003, over every route at once.
# ---------------------------------------------------------------------------


# (method, suffix, body). Parametrised rather than written out ten times: ten
# hand-written tests are ten chances to forget the check on the eleventh route
# someone adds later, and this list is the thing that fails when they do.
ROUTES = [
    ("POST", "", {"prompt": "p", "mode": "review"}),
    ("GET", "", None),
    ("GET", "/{task_id}", None),
    ("GET", "/{task_id}/steps", None),
    ("GET", "/{task_id}/steps/1", None),
    ("GET", "/{task_id}/diff", None),
    ("POST", "/{task_id}/accept", {}),
    ("POST", "/{task_id}/reject", {}),
    ("POST", "/{task_id}/cancel", None),
    ("POST", "/{task_id}/undo", None),
]


class TestOwnership:
    def test_every_route_is_covered(self) -> None:
        """The surface is ten routes; if it grows, this list has to too."""
        from src.main import create_app

        app = create_app(init_db_on_startup=False)
        mounted = {
            (method, route.path)
            for route in app.routes
            for method in getattr(route, "methods", set())
            if "/agent/tasks" in getattr(route, "path", "")
        }
        assert len(mounted) == len(ROUTES) == 10

    @pytest.mark.parametrize("method,suffix,body", ROUTES, ids=lambda v: str(v))
    def test_another_users_project_is_404(self, api, method, suffix, body) -> None:
        """E3. 404 and never 403: ADR 0003. A 403 confirms the project exists."""
        client, _ = api
        owner = auth(client, "owner@example.com")
        project_id = new_project(client, owner, "owned")
        task_id, _entry_id = reviewable(client, owner, project_id)
        # A real step at seq 1, so the detail route's 404 is the ownership
        # check's and not "no such step" standing in for it.
        with db() as session:
            session.add(AgentStep(task_id=task_id, seq=1, node="plan", iteration=1))
            session.commit()
        stranger = auth(client, "stranger@example.com")

        url = (
            f"/projects/{project_id}/agent/tasks"
            + suffix.format(task_id=task_id)
        )
        response = client.request(method, url, json=body, headers=stranger)

        assert response.status_code == 404, f"{method} {url} -> {response.status_code}"
        assert response.json()["success"] is False

    def test_a_task_of_another_project_is_404(self, api) -> None:
        """The second half of the check: the task has to belong to the project."""
        client, _ = api
        headers = auth(client, "crossed@example.com")
        first = new_project(client, headers, "first")
        second = new_project(client, headers, "second")
        task_id = submit(client, headers, first).json()["data"]["id"]

        response = client.get(
            f"/projects/{second}/agent/tasks/{task_id}", headers=headers
        )

        assert response.status_code == 404, response.text


# ---------------------------------------------------------------------------
# Reads: the list, the task, the transcript.
# ---------------------------------------------------------------------------


class TestReads:
    def test_tasks_are_listed_newest_first(self, api) -> None:
        client, _ = api
        headers = auth(client, "listed@example.com")
        project_id = new_project(client, headers)
        first = submit(client, headers, project_id).json()["data"]["id"]
        set_status(first, TASK_COMPLETED)
        second = submit(client, headers, project_id).json()["data"]["id"]

        response = client.get(f"/projects/{project_id}/agent/tasks", headers=headers)

        assert response.status_code == 200, response.text
        assert [row["id"] for row in response.json()["data"]] == [second, first]

    def test_steps_omit_the_tool_payloads(self, api) -> None:
        """E9. They hold truncated file bodies; the panel shows one line."""
        client, _ = api
        headers = auth(client, "steps@example.com")
        project_id = new_project(client, headers)
        task_id = submit(client, headers, project_id).json()["data"]["id"]
        with db() as session:
            session.add(AgentStep(
                task_id=task_id, seq=1, node="act", iteration=1,
                tool_name="read_file", tool_input={"path": "main.tex"},
                tool_output={"content": BODY, "content_sha256": content_hash(BODY)},
                message="Reading the file first.", duration_ms=2140,
                cost_microdollars=4200, output_tokens=120,
            ))
            session.commit()

        response = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}/steps", headers=headers
        )

        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["total"] == 1
        step = data["steps"][0]
        assert "tool_input" not in step
        assert "tool_output" not in step
        assert step["message"] == "Reading the file first."
        assert step["seq"] == 1
        assert step["node"] == "act"
        assert step["tool_name"] == "read_file"
        assert step["duration_ms"] == 2140
        # The price stays server-side -- see the task response above. It is
        # still recorded on the row and still summed for the daily cap.
        assert "cost_microdollars" not in step

    def test_a_tool_row_carries_a_summary_instead_of_its_payload(self, api) -> None:
        """The blank-row fix: a tool row has a name and now a readable line.

        Derived server-side from `tool_output`, which still does not ship --
        the list is polled every second and the payloads hold file bodies.
        """
        client, _ = api
        headers = auth(client, "summarised@example.com")
        project_id = new_project(client, headers)
        task_id = submit(client, headers, project_id).json()["data"]["id"]
        with db() as session:
            session.add_all([
                AgentStep(task_id=task_id, seq=1, node="plan", iteration=1,
                          message="I'll find the section first."),
                AgentStep(task_id=task_id, seq=2, node="tool", iteration=1,
                          tool_name="outline",
                          tool_output={"headings": 1, "result_bytes": 74}),
                AgentStep(task_id=task_id, seq=3, node="tool", iteration=2,
                          tool_name="read_file",
                          tool_output={"path": "main.tex", "version": 1,
                                       "content_sha256": content_hash(BODY),
                                       "result_bytes": 410}),
                AgentStep(task_id=task_id, seq=4, node="tool", iteration=3,
                          tool_name="edit_file",
                          tool_output={"path": "main.tex", "replaced": 1}),
                AgentStep(task_id=task_id, seq=5, node="tool", iteration=4,
                          tool_name="compile",
                          tool_output={"job_id": 1, "status": "success",
                                       "error_count": 0, "duration_ms": 3100,
                                       "diagnostic_sha256": None}),
                AgentStep(task_id=task_id, seq=6, node="finalise", iteration=4),
            ])
            session.commit()

        response = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}/steps", headers=headers
        )

        assert response.status_code == 200, response.text
        steps = response.json()["data"]["steps"]
        assert [step["summary"] for step in steps] == [
            None,
            "1 heading",
            "main.tex",
            "main.tex · 1 replacement",
            "success · 0 errors",
            None,
        ]
        # The constraint that made the rows blank in the first place still
        # holds: no payload on the polled list, at any size.
        for step in steps:
            assert "tool_input" not in step
            assert "tool_output" not in step

    def test_steps_page(self, api) -> None:
        client, _ = api
        headers = auth(client, "paged@example.com")
        project_id = new_project(client, headers)
        task_id = submit(client, headers, project_id).json()["data"]["id"]
        with db() as session:
            for seq in range(1, 6):
                session.add(AgentStep(task_id=task_id, seq=seq, node="plan",
                                      iteration=seq))
            session.commit()

        response = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}/steps",
            params={"limit": 2, "offset": 2}, headers=headers,
        )

        data = response.json()["data"]
        assert data["total"] == 5
        assert [step["seq"] for step in data["steps"]] == [3, 4]


class TestStepDetail:
    """The other half of the split: one step in full, fetched on demand."""

    def test_one_step_carries_the_payloads_the_list_omits(self, api) -> None:
        client, _ = api
        headers = auth(client, "detail@example.com")
        project_id = new_project(client, headers)
        task_id = submit(client, headers, project_id).json()["data"]["id"]
        with db() as session:
            session.add(AgentStep(
                task_id=task_id, seq=2, node="tool", iteration=1,
                tool_name="edit_file",
                tool_input={"path": "main.tex", "replace_all": False},
                tool_output={"path": "main.tex", "replaced": 1},
                message="Renamed the section.", duration_ms=310,
                input_tokens=900, cache_creation_tokens=10,
                cache_read_tokens=4000, output_tokens=120,
                cost_microdollars=4200,
            ))
            session.commit()

        response = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}/steps/2", headers=headers
        )

        assert response.status_code == 200, response.text
        step = response.json()["data"]
        assert step["tool_input"] == {"path": "main.tex", "replace_all": False}
        assert step["tool_output"] == {"path": "main.tex", "replaced": 1}
        assert step["seq"] == 2
        assert step["node"] == "tool"
        assert step["iteration"] == 1
        assert step["tool_name"] == "edit_file"
        assert step["message"] == "Renamed the section."
        assert step["error"] is None
        assert step["duration_ms"] == 310
        assert step["input_tokens"] == 900
        assert step["cache_creation_tokens"] == 10
        assert step["cache_read_tokens"] == 4000
        assert step["output_tokens"] == 120
        # The price stays server-side -- see the task response above. It is
        # still recorded on the row and still summed for the daily cap.
        assert "cost_microdollars" not in step
        assert step["payload_pruned"] is False
        assert step["created_at"]

    def test_a_seq_that_does_not_exist_is_404(self, api) -> None:
        client, _ = api
        headers = auth(client, "noseq@example.com")
        project_id = new_project(client, headers)
        task_id = submit(client, headers, project_id).json()["data"]["id"]

        response = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}/steps/99", headers=headers
        )

        assert response.status_code == 404, response.text

    def test_a_row_with_no_payload_is_not_reported_as_pruned(self, api) -> None:
        """A `plan` row never had a `tool_output`. Distinct from a redacted one."""
        client, _ = api
        headers = auth(client, "neverhad@example.com")
        project_id = new_project(client, headers)
        task_id = submit(client, headers, project_id).json()["data"]["id"]
        with db() as session:
            session.add(AgentStep(task_id=task_id, seq=1, node="plan", iteration=1,
                                  message="I'll find the section first."))
            session.commit()

        step = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}/steps/1", headers=headers
        ).json()["data"]

        assert step["tool_output"] is None
        assert step["payload_pruned"] is False

    def test_a_swept_row_says_the_payload_was_pruned(self, api) -> None:
        """§7.1. The sweep nulls the payload and keeps the row, so the panel is
        told "no longer retained" rather than handed an empty box.

        Pruned by the real `prune_step_payloads`, not by nulling the columns
        here: the flag is derived from the same two conditions that sweep
        selects on, and a hand-redacted row would not prove they agree.
        """
        from src.agent.sweeper import prune_step_payloads

        client, _ = api
        headers = auth(client, "pruned@example.com")
        project_id = new_project(client, headers)
        task_id = submit(client, headers, project_id).json()["data"]["id"]
        settings = get_settings()
        with db() as session:
            session.add(AgentStep(
                task_id=task_id, seq=1, node="tool", iteration=1,
                tool_name="read_file",
                tool_input={"path": "main.tex", "offset": 0, "limit": 400},
                tool_output={"path": "main.tex", "version": 1,
                             "content_sha256": content_hash(BODY)},
                message="Reading the file first.", cost_microdollars=4200,
            ))
            task = session.get(AgentTask, task_id)
            task.status = TASK_COMPLETED
            task.finished_at = utc_now() - timedelta(
                days=settings.agent_step_payload_retention_days + 1
            )
            session.add(task)
            session.commit()
            assert prune_step_payloads(session, settings) == 1
            session.commit()

        step = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}/steps/1", headers=headers
        ).json()["data"]

        assert step["payload_pruned"] is True
        assert step["tool_input"] is None
        assert step["tool_output"] is None
        assert step["message"] is None
        # The row and its counters survive the redaction, which is the point of
        # keeping it: the audit trail outlives the file bodies.
        assert step["tool_name"] == "read_file"
        # The price stays server-side -- see the task response above. It is
        # still recorded on the row and still summed for the daily cap.
        assert "cost_microdollars" not in step

    def test_a_terminal_task_inside_retention_is_not_pruned(self, api) -> None:
        """The flag tracks the sweep's window, not merely "finished"."""
        client, _ = api
        headers = auth(client, "retained@example.com")
        project_id = new_project(client, headers)
        task_id = submit(client, headers, project_id).json()["data"]["id"]
        with db() as session:
            session.add(AgentStep(
                task_id=task_id, seq=1, node="tool", iteration=1,
                tool_name="outline", tool_output={"headings": 1},
            ))
            task = session.get(AgentTask, task_id)
            task.status = TASK_COMPLETED
            task.finished_at = utc_now() - timedelta(days=1)
            session.add(task)
            session.commit()

        step = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}/steps/1", headers=headers
        ).json()["data"]

        assert step["payload_pruned"] is False
        assert step["tool_output"] == {"headings": 1}


# ---------------------------------------------------------------------------
# E10 -- the diff.
# ---------------------------------------------------------------------------


class TestDiff:
    def test_reports_a_clean_row(self, api) -> None:
        client, _ = api
        headers = auth(client, "diff@example.com")
        project_id = new_project(client, headers)
        task_id, _entry_id = reviewable(client, headers, project_id)

        response = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}/diff", headers=headers
        )

        assert response.status_code == 200, response.text
        files = response.json()["data"]["files"]
        assert len(files) == 1
        assert files[0] == {
            "path": "main.tex", "op": "edit", "status": "pending",
            "preview_content": EDITED, "conflicted": False, "drifted": False,
        }

    def test_a_row_whose_anchor_vanished_is_conflicted(self, api) -> None:
        """E10. Called out, not hidden: accept would refuse this one."""
        client, _ = api
        headers = auth(client, "conflicted@example.com")
        project_id = new_project(client, headers)
        task_id, entry_id = reviewable(client, headers, project_id)
        write(entry_id, BODY.replace("line 1", "something else entirely"))

        files = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}/diff", headers=headers
        ).json()["data"]["files"]

        assert files[0]["conflicted"] is True
        assert files[0]["drifted"] is True

    def test_a_file_that_moved_elsewhere_is_drifted_but_not_conflicted(self, api) -> None:
        """E10. Drift is a warning the panel shows without blocking accept."""
        client, _ = api
        headers = auth(client, "drifted@example.com")
        project_id = new_project(client, headers)
        task_id, entry_id = reviewable(client, headers, project_id)
        # A human editing a different paragraph: the anchor still matches, so
        # accept applies this row happily.
        write(entry_id, BODY + "\na new paragraph")

        files = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}/diff", headers=headers
        ).json()["data"]["files"]

        assert files[0]["drifted"] is True
        assert files[0]["conflicted"] is False
        # And it really is appliable, which is what makes drift a warning.
        assert client.post(
            f"/projects/{project_id}/agent/tasks/{task_id}/accept", headers=headers
        ).json()["data"][0]["status"] == "applied"

    def test_a_file_the_agent_edited_and_read_back_has_not_drifted(self, api) -> None:
        """B3. Drift means SOMETHING ELSE changed the file, and the agent's own
        staged edit is not something else.

        Driven through the real tools rather than hand-built rows, because the
        bug lived in what the tools record: `read_file` serves the
        overlay-merged view, so the hash it wrote after the edit was of the
        run's own staged content. Comparing that against the project made
        `drifted` true on essentially every reviewed file, which trains the
        user to ignore the warning.
        """
        client, _ = api
        headers = auth(client, "readback@example.com")
        project_id = new_project(client, headers)
        task_id, entry_id = agent_run(client, headers, project_id)
        ctx = tool_ctx(task_id)

        read_file(ctx, "main.tex")
        edit_file(ctx, "main.tex", "line 1", "LINE ONE")
        reread = read_file(ctx, "main.tex")

        # The precondition the bug needed: the agent really does read back its
        # own staged text, so the last recorded read hash is NOT the project's.
        assert "LINE ONE" in reread.content
        assert reread.content_sha256 != content_hash(latest(entry_id))

        set_status(task_id, TASK_AWAITING_REVIEW)
        files = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}/diff", headers=headers
        ).json()["data"]["files"]

        assert files[0]["drifted"] is False
        assert files[0]["conflicted"] is False

    def test_the_file_this_run_applied_has_not_drifted(self, api) -> None:
        """Accept moving the project is this run changing it, not someone else.

        The baseline moves with it: once accept has written, the run's
        committed content is the snapshot it wrote, so comparing against the
        pre-accept base would flag every file the panel had just applied.
        """
        client, _ = api
        headers = auth(client, "applied@example.com")
        project_id = new_project(client, headers)
        task_id, _entry_id = reviewable(client, headers, project_id)
        assert client.post(
            f"/projects/{project_id}/agent/tasks/{task_id}/accept", headers=headers
        ).json()["data"][0]["status"] == "applied"

        files = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}/diff", headers=headers
        ).json()["data"]["files"]

        assert files[0]["status"] == "applied"
        assert files[0]["drifted"] is False

    def test_a_file_changed_outside_the_run_has_drifted(self, api) -> None:
        """B3's other half: real drift still reports. Same run as above, plus a
        snapshot written straight to the project -- a human editing in the
        editor while the review waits.
        """
        client, _ = api
        headers = auth(client, "outside@example.com")
        project_id = new_project(client, headers)
        task_id, entry_id = agent_run(client, headers, project_id)
        ctx = tool_ctx(task_id)

        read_file(ctx, "main.tex")
        edit_file(ctx, "main.tex", "line 1", "LINE ONE")
        read_file(ctx, "main.tex")
        # Something other than this run: a new committed snapshot. A different
        # paragraph, so the staged edit's anchor still matches and this is drift
        # and not a conflict.
        write(entry_id, BODY + "\na new paragraph")

        set_status(task_id, TASK_AWAITING_REVIEW)
        files = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}/diff", headers=headers
        ).json()["data"]["files"]

        assert files[0]["drifted"] is True
        assert files[0]["conflicted"] is False


# ---------------------------------------------------------------------------
# E8 -- accept, reject and undo are Phase 1's functions.
# ---------------------------------------------------------------------------


class TestAcceptRejectUndo:
    def test_accept_applies_and_the_snapshot_changes(self, api) -> None:
        client, _ = api
        headers = auth(client, "accept@example.com")
        project_id = new_project(client, headers)
        task_id, entry_id = reviewable(client, headers, project_id)

        response = client.post(
            f"/projects/{project_id}/agent/tasks/{task_id}/accept", headers=headers
        )

        assert response.status_code == 200, response.text
        applied = response.json()["data"]
        assert [(row["path"], row["status"]) for row in applied] == [
            ("main.tex", "applied")
        ]
        assert latest(entry_id) == EDITED
        task = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}", headers=headers
        ).json()["data"]
        assert task["status"] == "completed"
        assert task["undo_available"] is True

    def test_accept_takes_named_paths(self, api) -> None:
        client, _ = api
        headers = auth(client, "named@example.com")
        project_id = new_project(client, headers)
        task_id, entry_id = reviewable(client, headers, project_id)
        other_id = seed_file(project_id, "notes.tex")
        stage_edit(task_id, other_id, path="notes.tex")

        response = client.post(
            f"/projects/{project_id}/agent/tasks/{task_id}/accept",
            json={"paths": ["notes.tex"]}, headers=headers,
        )

        assert [row["path"] for row in response.json()["data"]] == ["notes.tex"]
        assert latest(other_id) == EDITED
        assert latest(entry_id) == BODY
        # One file of two is not the end of the review.
        assert client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}", headers=headers
        ).json()["data"]["status"] == "awaiting_review"

    def test_reject_leaves_the_project_untouched(self, api) -> None:
        client, _ = api
        headers = auth(client, "reject@example.com")
        project_id = new_project(client, headers)
        task_id, entry_id = reviewable(client, headers, project_id)

        response = client.post(
            f"/projects/{project_id}/agent/tasks/{task_id}/reject", headers=headers
        )

        assert response.status_code == 200, response.text
        assert [row["status"] for row in response.json()["data"]] == ["rejected"]
        assert latest(entry_id) == BODY
        assert client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}", headers=headers
        ).json()["data"]["status"] == "rejected"

    def test_undo_restores_what_accept_wrote_over(self, api) -> None:
        client, _ = api
        headers = auth(client, "undo@example.com")
        project_id = new_project(client, headers)
        task_id, entry_id = reviewable(client, headers, project_id)
        client.post(
            f"/projects/{project_id}/agent/tasks/{task_id}/accept", headers=headers
        )

        response = client.post(
            f"/projects/{project_id}/agent/tasks/{task_id}/undo", headers=headers
        )

        assert response.status_code == 200, response.text
        assert [row["status"] for row in response.json()["data"]] == ["undone"]
        assert latest(entry_id) == BODY
        task = client.get(
            f"/projects/{project_id}/agent/tasks/{task_id}", headers=headers
        ).json()["data"]
        assert task["undo_available"] is False

    def test_undo_is_409_once_the_file_has_moved_on(self, api) -> None:
        client, _ = api
        headers = auth(client, "stale-undo@example.com")
        project_id = new_project(client, headers)
        task_id, entry_id = reviewable(client, headers, project_id)
        client.post(
            f"/projects/{project_id}/agent/tasks/{task_id}/accept", headers=headers
        )
        write(entry_id, EDITED + "\nwork done since")

        response = client.post(
            f"/projects/{project_id}/agent/tasks/{task_id}/undo", headers=headers
        )

        assert response.status_code == 409, response.text
        assert latest(entry_id) == EDITED + "\nwork done since"


# ---------------------------------------------------------------------------
# E7 -- cancel.
# ---------------------------------------------------------------------------


class TestCancel:
    def test_cancel_also_cancels_an_in_flight_compile(self, api) -> None:
        """E7. Otherwise the user waits out a 300-second build on a spinner."""
        client, _ = api
        headers = auth(client, "cancel@example.com")
        project_id = new_project(client, headers)
        task_id = submit(client, headers, project_id).json()["data"]["id"]
        with db() as session:
            job = CompileJob(project_id=project_id, engine="pdflatex",
                             status=STATUS_RUNNING, agent_task_id=task_id)
            session.add(job)
            session.commit()
            session.refresh(job)
            job_id = job.id

        response = client.post(
            f"/projects/{project_id}/agent/tasks/{task_id}/cancel", headers=headers
        )

        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["status"] == "cancelled"
        assert data["finished_at"] is not None
        with db() as session:
            assert session.get(CompileJob, job_id).status == STATUS_CANCELLED

    def test_cancel_leaves_another_tasks_compile_alone(self, api) -> None:
        client, _ = api
        headers = auth(client, "cancel-scope@example.com")
        project_id = new_project(client, headers)
        task_id = submit(client, headers, project_id).json()["data"]["id"]
        with db() as session:
            job = CompileJob(project_id=project_id, engine="pdflatex",
                             status=STATUS_RUNNING)
            session.add(job)
            session.commit()
            session.refresh(job)
            job_id = job.id

        client.post(
            f"/projects/{project_id}/agent/tasks/{task_id}/cancel", headers=headers
        )

        with db() as session:
            assert session.get(CompileJob, job_id).status == STATUS_RUNNING

    def test_cancel_frees_the_projects_slot(self, api) -> None:
        client, _ = api
        headers = auth(client, "cancel-slot@example.com")
        project_id = new_project(client, headers)
        task_id = submit(client, headers, project_id).json()["data"]["id"]

        client.post(
            f"/projects/{project_id}/agent/tasks/{task_id}/cancel", headers=headers
        )

        assert submit(client, headers, project_id).status_code == 201

    def test_cancelling_a_finished_run_is_409(self, api) -> None:
        client, _ = api
        headers = auth(client, "cancel-twice@example.com")
        project_id = new_project(client, headers)
        task_id = submit(client, headers, project_id).json()["data"]["id"]
        client.post(
            f"/projects/{project_id}/agent/tasks/{task_id}/cancel", headers=headers
        )

        response = client.post(
            f"/projects/{project_id}/agent/tasks/{task_id}/cancel", headers=headers
        )

        assert response.status_code == 409, response.text


def test_cancelling_a_queued_run_still_says_why_it_stopped(api) -> None:
    """A run cancelled before the worker picks it up never reaches `observe`.

    `observe` is what normally writes the cancellation reason, by noticing the
    status on its next pass -- but a QUEUED task has no workflow running to
    notice anything, so the field stayed NULL for ever on the one terminal
    state that most obviously has a reason. Seen live in the panel: cancelled,
    finished, and nothing to show the user.
    """
    client, _ = api
    headers = auth(client, "cancel-reason@example.com")
    project_id = new_project(client, headers)
    task_id = submit(client, headers, project_id).json()["data"]["id"]

    cancelled = client.post(
        f"/projects/{project_id}/agent/tasks/{task_id}/cancel", headers=headers
    ).json()["data"]

    assert cancelled["status"] == "cancelled"
    assert cancelled["halt_reason"] is not None
    # `observe`'s own constant, so the panel never has to match two wordings
    # for one event.
    assert cancelled["halt_reason"].startswith("cancelled:")


# ---------------------------------------------------------------------------
# The one-shot edit. No task, no overlay, no poll -- and the same daily cap.
# ---------------------------------------------------------------------------


def reply(monkeypatch: pytest.MonkeyPatch, *responses) -> StubModel:
    """Script the model behind the quick-edit route.

    Patched at `build_client`, so the REAL `quick_edit` runs -- prompt, guards,
    refusal handling and pricing -- with only the SDK call stubbed. Patching
    the service's own `run_quick_edit` instead would prove nothing about the
    cost that gets recorded.
    """
    from src.agent import quick_edit as quick_edit_module

    stub = StubModel(list(responses))
    monkeypatch.setattr(
        quick_edit_module, "build_client",
        lambda settings: SimpleNamespace(messages=stub),
    )
    return stub


def edit(client: TestClient, headers: dict[str, str], project_id: int, **body):
    payload = {"selection": "The results was good.", "instruction": "fix grammar", **body}
    return client.post(
        f"/projects/{project_id}/agent/quick-edit", json=payload, headers=headers
    )


def quick_edit_rows(uid: int) -> list[AgentQuickEdit]:
    with db() as session:
        return list(session.exec(
            select(AgentQuickEdit).where(AgentQuickEdit.user_id == uid)
        ).all())


class TestQuickEdit:
    def test_returns_the_replacement_and_creates_no_task(self, api, monkeypatch) -> None:
        """The whole point: text in, text out, nothing to track. The editor
        applies it to the selection it already has and Monaco undoes it."""
        client, enqueued = api
        headers = auth(client, "qe-happy@example.com")
        project_id = new_project(client, headers)
        reply(monkeypatch, stub_response(text="The results were good.", output_tokens=8))

        response = edit(client, headers, project_id)

        assert response.status_code == 200, response.text
        assert response.json()["data"] == {"replacement": "The results were good."}
        # No run, so nothing was queued and the project's active slot is free.
        assert enqueued == []
        assert client.get(
            f"/projects/{project_id}/agent/tasks", headers=headers
        ).json()["data"] == []

    def test_the_selection_and_instruction_reach_the_model(self, api, monkeypatch) -> None:
        client, _ = api
        headers = auth(client, "qe-prompt@example.com")
        project_id = new_project(client, headers)
        stub = reply(monkeypatch, stub_response(text="x"))

        edit(client, headers, project_id,
             selection="  \\emph{draft} text\n", instruction="make it formal",
             path="chapters/one.tex")

        sent = stub.calls[0]["messages"][0]["content"]
        assert "  \\emph{draft} text\n" in sent
        assert "make it formal" in sent
        assert "chapters/one.tex" in sent

    def test_the_cost_is_recorded(self, api, monkeypatch) -> None:
        """800 input at $5/Mtok plus 100 output at $25/Mtok is 6500 µ$."""
        client, _ = api
        headers = auth(client, "qe-cost@example.com")
        project_id = new_project(client, headers)
        reply(monkeypatch, stub_response(text="x", input_tokens=800, output_tokens=100))

        edit(client, headers, project_id)

        rows = quick_edit_rows(user_id("qe-cost@example.com"))
        assert len(rows) == 1
        assert rows[0].project_id == project_id
        assert rows[0].input_tokens == 800
        assert rows[0].output_tokens == 100
        assert rows[0].cost_microdollars == 6500

    def test_the_daily_cap_counts_what_a_quick_edit_spent(self, api, monkeypatch) -> None:
        """The load-bearing one, end to end: a quick edit must move the number
        `budget.py` returns, or this route is uncapped AI spend. 800_000 input
        tokens at $5/Mtok is $4, and (5_000_000 - 4_000_000) // 25 = 40_000 --
        against the 200_000 a user who has spent nothing gets (E4, above)."""
        client, _ = api
        headers = auth(client, "qe-cap@example.com")
        project_id = new_project(client, headers)
        reply(monkeypatch, stub_response(text="x", input_tokens=800_000))

        assert edit(client, headers, project_id).status_code == 200

        # Same cap, narrower ceiling -- the quick edit spent from it.
        assert submit(client, headers, project_id).json()["data"]["max_tokens"] == 40_000

    def test_429_past_the_cap_and_the_model_is_never_called(self, api, monkeypatch) -> None:
        client, _ = api
        headers = auth(client, "qe-broke@example.com")
        project_id = new_project(client, headers)
        spend(user_id("qe-broke@example.com"), project_id, 4_990_000)
        stub = reply(monkeypatch)

        response = edit(client, headers, project_id)

        assert response.status_code == 429, response.text
        assert response.json()["success"] is False
        # Refused before the request, so nothing was spent and nothing recorded.
        assert stub.calls == []
        assert quick_edit_rows(user_id("qe-broke@example.com")) == []

    def test_an_oversized_selection_is_413(self, api, monkeypatch) -> None:
        client, _ = api
        headers = auth(client, "qe-huge@example.com")
        project_id = new_project(client, headers)
        stub = reply(monkeypatch)
        settings = get_settings()

        response = edit(client, headers, project_id,
                        selection="x" * (settings.agent_max_read_bytes + 1))

        assert response.status_code == 413, response.text
        assert stub.calls == []

    def test_a_refusal_is_422_and_still_charged(self, api, monkeypatch) -> None:
        """A refusal is an HTTP 200 that billed for the input it declined, so
        the spend row has to outlive the error the user sees."""
        client, _ = api
        headers = auth(client, "qe-refused@example.com")
        project_id = new_project(client, headers)
        reply(monkeypatch, stub_response(stop_reason="refusal", input_tokens=400))

        response = edit(client, headers, project_id)

        assert response.status_code == 422, response.text
        assert response.json()["success"] is False
        rows = quick_edit_rows(user_id("qe-refused@example.com"))
        assert len(rows) == 1
        assert rows[0].cost_microdollars == 2000

    def test_an_empty_selection_is_422(self, api, monkeypatch) -> None:
        client, _ = api
        headers = auth(client, "qe-empty@example.com")
        project_id = new_project(client, headers)
        reply(monkeypatch)

        assert edit(client, headers, project_id, selection="").status_code == 422

    def test_another_users_project_is_404_never_403(self, api, monkeypatch) -> None:
        """ADR 0003, for the tenth route as for the other nine: a 403 would
        confirm the project exists."""
        client, _ = api
        owner = auth(client, "qe-owner@example.com")
        project_id = new_project(client, owner, "owned")
        stranger = auth(client, "qe-stranger@example.com")
        stub = reply(monkeypatch, stub_response(text="x"))

        response = edit(client, stranger, project_id)

        assert response.status_code == 404, response.text
        assert response.json()["success"] is False
        # Ownership is resolved before anything is spent.
        assert stub.calls == []

    def test_the_route_is_mounted_once(self, api) -> None:
        """The surface grew by exactly one route; `TestOwnership` filters on
        `/agent/tasks` and so cannot see this one."""
        from src.main import create_app

        app = create_app(init_db_on_startup=False)
        mounted = {
            (method, route.path)
            for route in app.routes
            for method in getattr(route, "methods", set())
            if "/agent/quick-edit" in getattr(route, "path", "")
        }
        assert mounted == {("POST", "/projects/{project_id}/agent/quick-edit")}


# ---------------------------------------------------------------------------
# Conversations: create one, list them, continue one.
# ---------------------------------------------------------------------------

CONVERSATION_ROUTES = [
    ("POST", {"title": "chapter one"}),
    ("GET", None),
]


def conversations(client: TestClient, headers: dict[str, str], project_id: int):
    return client.get(
        f"/projects/{project_id}/agent/conversations", headers=headers)


def new_conversation(
    client: TestClient, headers: dict[str, str], project_id: int, title="thread"
):
    return client.post(
        f"/projects/{project_id}/agent/conversations",
        json={"title": title}, headers=headers,
    )


class TestConversations:
    def test_create_returns_the_conversation(self, api) -> None:
        client, _ = api
        headers = auth(client, "threads@example.com")
        project_id = new_project(client, headers)

        response = new_conversation(client, headers, project_id, "chapter one")

        assert response.status_code == 201, response.text
        data = response.json()["data"]
        assert data["title"] == "chapter one"
        assert data["id"] is not None

    def test_the_list_is_scoped_to_the_project(self, api) -> None:
        """A thread belongs to one project, like every other agent row.

        The panel asks per project, so a list that leaked another project's
        threads would offer the user a conversation about a different document.
        """
        client, _ = api
        headers = auth(client, "scoped@example.com")
        mine = new_project(client, headers, "mine")
        other = new_project(client, headers, "other")
        new_conversation(client, headers, mine, "about mine")
        new_conversation(client, headers, other, "about other")

        titles = [row["title"] for row in conversations(client, headers, mine).json()["data"]]

        assert titles == ["about mine"]

    def test_the_list_is_most_recently_used_first(self, api) -> None:
        """Recents, not creations: the panel reopens where work left off."""
        client, _ = api
        headers = auth(client, "recents@example.com")
        project_id = new_project(client, headers)
        first = new_conversation(client, headers, project_id, "first").json()["data"]["id"]
        new_conversation(client, headers, project_id, "second")

        # Continuing the OLDER thread has to move it to the top.
        submit(client, headers, project_id, conversation_id=first)

        titles = [row["title"]
                  for row in conversations(client, headers, project_id).json()["data"]]
        assert titles == ["first", "second"]

    def test_a_submit_can_continue_a_conversation(self, api) -> None:
        client, _ = api
        headers = auth(client, "continue@example.com")
        project_id = new_project(client, headers)
        conversation_id = new_conversation(client, headers, project_id).json()["data"]["id"]

        response = submit(client, headers, project_id, conversation_id=conversation_id)

        assert response.status_code == 201, response.text
        assert response.json()["data"]["conversation_id"] == conversation_id
        with db() as session:
            task = session.get(AgentTask, response.json()["data"]["id"])
            assert task.conversation_id == conversation_id

    def test_a_submit_without_a_conversation_still_works(self, api) -> None:
        """The unthreaded path stays exactly as it was."""
        client, _ = api
        headers = auth(client, "plain@example.com")
        project_id = new_project(client, headers)

        response = submit(client, headers, project_id)

        assert response.status_code == 201, response.text
        assert response.json()["data"]["conversation_id"] is None

    def test_another_projects_conversation_is_404(self, api) -> None:
        """The same two-sided check every task route makes -- ADR 0003.

        Without it, a submit could attach this project's run to a thread about
        another document and the agent would read a conversation it has no
        business seeing.
        """
        client, _ = api
        headers = auth(client, "crossthread@example.com")
        first = new_project(client, headers, "first")
        second = new_project(client, headers, "second")
        conversation_id = new_conversation(client, headers, first).json()["data"]["id"]

        response = submit(client, headers, second, conversation_id=conversation_id)

        assert response.status_code == 404, response.text

    def test_continuing_a_thread_with_a_run_active_is_still_409(self, api) -> None:
        """One active run per project, unchanged.

        The review lifecycle is per message and accepted as you go, so the next
        message waits for this one to be reviewed. Threading does not relax
        this and must not: two overlays interleaved on one project is the state
        the lock exists to prevent.
        """
        client, _ = api
        headers = auth(client, "stilllocked@example.com")
        project_id = new_project(client, headers)
        conversation_id = new_conversation(client, headers, project_id).json()["data"]["id"]
        submit(client, headers, project_id, conversation_id=conversation_id)

        response = submit(client, headers, project_id, conversation_id=conversation_id)

        assert response.status_code == 409, response.text


class TestConversationOwnership:
    def test_every_conversation_route_is_covered(self) -> None:
        """Two routes; if the surface grows, this list has to too."""
        from src.main import create_app

        app = create_app(init_db_on_startup=False)
        mounted = {
            (method, route.path)
            for route in app.routes
            for method in getattr(route, "methods", set())
            if "/agent/conversations" in getattr(route, "path", "")
        }
        assert len(mounted) == len(CONVERSATION_ROUTES) == 2

    @pytest.mark.parametrize("method,body", CONVERSATION_ROUTES, ids=lambda v: str(v))
    def test_another_users_project_is_404(self, api, method, body) -> None:
        client, _ = api
        owner = auth(client, "convowner@example.com")
        project_id = new_project(client, owner, "owned")
        new_conversation(client, owner, project_id)
        stranger = auth(client, "convstranger@example.com")

        response = client.request(
            method, f"/projects/{project_id}/agent/conversations",
            json=body, headers=stranger,
        )

        assert response.status_code == 404, response.text
        assert response.json()["success"] is False
