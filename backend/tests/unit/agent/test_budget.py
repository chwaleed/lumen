"""E4, E5, E6: the spend cap, and the clamp that makes it real.

The arithmetic is tested with no database at all -- `clamp` is a pure function
of what was spent and the settings, which is the whole reason it is one. The
window and the per-user summation need rows, so they get the file-backed engine
`test_sweeper.py` uses.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlmodel import Session

from src.agent.budget import WINDOW, clamp, spent_microdollars, user_budget
from src.agent.models import TASK_COMPLETED, AgentTask
from src.core.config import Settings
from src.core.security import utc_now
from src.db.session import _engines, get_engine, init_db
from src.projects.models import Project


@pytest.fixture()
def fx(tmp_path: Path):
    from src.auth.models import User
    from src.auth.utils import hash_password

    url = f"sqlite:///{(tmp_path / 'budget.db').as_posix()}"
    settings = Settings(database_url=url)
    init_db(settings)
    engine = get_engine(settings)
    with Session(engine) as s:
        user = User(name="B", email="budget@example.com",
                    password_hash=hash_password("password123"))
        other = User(name="O", email="other@example.com",
                     password_hash=hash_password("password123"))
        s.add(user); s.add(other); s.commit(); s.refresh(user); s.refresh(other)
        first = Project(name="first", user_id=user.id)
        second = Project(name="second", user_id=user.id)
        theirs = Project(name="theirs", user_id=other.id)
        s.add(first); s.add(second); s.add(theirs); s.commit()
        s.refresh(first); s.refresh(second); s.refresh(theirs)
        yield settings, engine, user.id, other.id, first.id, second.id, theirs.id
    _engines.pop(url, None)
    engine.dispose()


def spend(session: Session, user_id: int, project_id: int, cost: int, *, age=None) -> AgentTask:
    task = AgentTask(
        project_id=project_id, user_id=user_id, prompt="p", mode="review",
        status=TASK_COMPLETED, max_iterations=25, max_compiles=20,
        max_tokens=2_000_000, cost_microdollars=cost,
        **({"created_at": utc_now() - age} if age else {}),
    )
    session.add(task); session.commit(); session.refresh(task)
    return task


class TestClamp:
    """E4. Without this, a $5 cap admits an $18 run."""

    def test_a_fresh_user_gets_what_the_cap_buys_not_the_per_run_ceiling(self) -> None:
        # $5 at $25/Mtok is 200k output tokens -- an order of magnitude under
        # the 2M per-run ceiling, which is exactly the point.
        settings = Settings(database_url="sqlite://")

        budget = clamp(0, settings)

        assert budget.remaining == 5_000_000
        assert budget.max_tokens == 200_000
        assert budget.max_tokens < settings.agent_max_tokens

    def test_the_ceiling_shrinks_with_what_is_left(self) -> None:
        settings = Settings(database_url="sqlite://")

        budget = clamp(4_000_000, settings)

        assert budget.remaining == 1_000_000
        # remaining // round(AGENT_OUTPUT_COST_PER_MTOK)
        assert budget.max_tokens == 40_000

    def test_a_spent_out_user_can_afford_nothing(self) -> None:
        settings = Settings(database_url="sqlite://")

        # Over the cap, not merely at it: a clamped run can still overshoot its
        # own ceiling by its last turn, so `remaining` has to floor at zero
        # rather than go negative and hand back a negative ceiling.
        budget = clamp(6_000_000, settings)

        assert budget.remaining == 0
        assert budget.max_tokens == 0

    def test_the_per_run_ceiling_still_wins_when_the_cap_is_generous(self) -> None:
        settings = Settings(database_url="sqlite://",
                            AGENT_USER_COST_CAP_MICRODOLLARS=10_000_000_000)

        budget = clamp(0, settings)

        assert budget.max_tokens == settings.agent_max_tokens

    def test_priced_at_the_output_rate_not_the_input_one(self) -> None:
        """The conservative direction: a run billed at input rates under-spends."""
        settings = Settings(database_url="sqlite://")

        at_output = clamp(0, settings).max_tokens
        at_input = 5_000_000 // round(settings.agent_input_cost_per_mtok)

        assert at_output < at_input

    def test_a_zero_price_is_not_a_division_by_zero(self) -> None:
        settings = Settings(database_url="sqlite://", AGENT_OUTPUT_COST_PER_MTOK=0.0)

        assert clamp(0, settings).max_tokens == settings.agent_max_tokens


class TestWindow:
    """E6. Rolling 24h, per user, summed across their projects."""

    def test_a_task_from_25_hours_ago_does_not_count(self, fx) -> None:
        settings, engine, uid, _other, first, _second, _theirs = fx
        with Session(engine) as s:
            spend(s, uid, first, 3_000_000, age=timedelta(hours=25))

            assert spent_microdollars(s, uid) == 0
            assert user_budget(s, uid, settings).max_tokens == 200_000

    def test_a_task_from_23_hours_ago_does(self, fx) -> None:
        settings, engine, uid, _other, first, _second, _theirs = fx
        with Session(engine) as s:
            spend(s, uid, first, 3_000_000, age=timedelta(hours=23))

            assert spent_microdollars(s, uid) == 3_000_000
            assert user_budget(s, uid, settings).max_tokens == 80_000

    def test_spend_sums_across_the_users_projects(self, fx) -> None:
        """Per user, not per project -- per project is what the attack walks around."""
        settings, engine, uid, _other, first, second, _theirs = fx
        with Session(engine) as s:
            spend(s, uid, first, 2_000_000)
            spend(s, uid, second, 2_500_000)

            assert spent_microdollars(s, uid) == 4_500_000
            assert user_budget(s, uid, settings).max_tokens == 20_000

    def test_another_users_spend_is_not_charged_here(self, fx) -> None:
        settings, engine, uid, other, _first, _second, theirs = fx
        with Session(engine) as s:
            spend(s, other, theirs, 5_000_000)

            assert spent_microdollars(s, uid) == 0
            assert user_budget(s, uid, settings).max_tokens == 200_000

    def test_the_window_is_a_day(self) -> None:
        assert WINDOW == timedelta(hours=24)
