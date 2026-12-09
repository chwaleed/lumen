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

from src.agent.budget import (
    WINDOW,
    clamp,
    is_costly,
    run_ceiling_microdollars,
    spent_microdollars,
    user_budget,
)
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


def spend(session: Session, user_id: int, project_id: int, cost: int, *, age=None,
          model: str = "claude-opus-5") -> AgentTask:
    task = AgentTask(
        project_id=project_id, user_id=user_id, prompt="p", mode="review", model=model,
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

    def test_the_rate_is_the_submitted_model_s_own(self) -> None:
        """Without this the cap bills every model at Opus rates.

        $5 buys 200k Opus tokens and a million Haiku ones, so pricing a Haiku
        submit at $25/Mtok cuts the run to a fifth of what the user actually
        paid for -- the clamp binding five times harder than the cap says.
        """
        settings = Settings(database_url="sqlite://")

        assert clamp(0, settings, "claude-opus-5").max_tokens == 200_000
        assert clamp(0, settings, "claude-sonnet-5").max_tokens == 333_333
        assert clamp(0, settings, "claude-haiku-4-5").max_tokens == 1_000_000

    def test_the_per_run_ceiling_still_caps_a_cheap_model(self) -> None:
        """A cheap model does not buy its way past `agent_max_tokens`."""
        settings = Settings(database_url="sqlite://", AGENT_MAX_TOKENS=300_000)

        assert clamp(0, settings, "claude-haiku-4-5").max_tokens == 300_000

    def test_no_model_keeps_the_configured_rate(self) -> None:
        """A caller with no model in hand is priced exactly as before."""
        settings = Settings(database_url="sqlite://", AGENT_OUTPUT_COST_PER_MTOK=50.0)

        assert clamp(0, settings, None).max_tokens == 100_000


class TestWindow:
    """E6. Rolling 24h, per user, summed across their projects."""

    def test_a_thread_of_mixed_models_sums_to_what_it_cost(self, fx) -> None:
        """The daily total is costs ALREADY PRICED per run, so mixing models
        inside a window is just addition -- no rate is applied twice, and the
        cheap runs do not get re-priced at the expensive model's rate."""
        settings, engine, uid, _other, first, _second, _theirs = fx
        with Session(engine) as s:
            spend(s, uid, first, 2_000_000, model="claude-opus-5")
            spend(s, uid, first, 400_000, model="claude-haiku-4-5")
            spend(s, uid, first, 600_000, model="claude-sonnet-5")

            assert spent_microdollars(s, uid) == 3_000_000
            # $2 left, and what that buys now depends on the NEXT model.
            assert user_budget(s, uid, settings, "claude-opus-5").max_tokens == 80_000
            assert user_budget(
                s, uid, settings, "claude-haiku-4-5").max_tokens == 400_000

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


class TestIsCostly:
    """The warning that a run is spending heavily, while it can still be stopped.

    A SHARE of the run's own ceiling rather than a figure in microdollars, so
    the same setting keeps meaning the same thing on a cheaper plan: submit
    clamps `max_tokens` to what the user could afford, so a smaller budget
    produces a smaller ceiling and trips this sooner.
    """

    def _task(self, cost: int, max_tokens: int = 200_000,
              model: str = "claude-opus-5") -> AgentTask:
        return AgentTask(
            project_id=1, user_id=1, prompt="p", mode="review", model=model,
            status=TASK_COMPLETED, max_iterations=25, max_compiles=20,
            max_tokens=max_tokens, cost_microdollars=cost,
        )

    def test_the_ceiling_follows_the_model_the_run_used(self) -> None:
        """Read off the ROW, not the settings.

        A run is reviewed and polled long after it started, and a thread mixes
        models, so the only honest source for "the most this run could cost"
        is the model stored on the run itself.
        """
        settings = Settings()

        opus = run_ceiling_microdollars(self._task(0), settings)
        haiku = run_ceiling_microdollars(
            self._task(0, model="claude-haiku-4-5"), settings)

        assert opus == 5_000_000
        assert haiku == 1_000_000

    def test_a_cheap_run_is_flagged_against_its_own_cheaper_ceiling(self) -> None:
        """The same spend is a bigger share of a Haiku run's ceiling, which is
        exactly the user who needs telling -- priced at Opus rates it would
        stay silent until it had spent five times as much."""
        settings = Settings(AGENT_COSTLY_BUDGET_SHARE=0.05)
        spend = 100_000

        assert is_costly(self._task(spend), settings) is False
        assert is_costly(self._task(spend, model="claude-haiku-4-5"), settings) is True

    def test_the_ceiling_is_the_most_the_run_could_cost(self) -> None:
        # Priced at the OUTPUT rate like the rest of this module, so it is a
        # true upper bound whatever mix the run actually bills at.
        settings = Settings(AGENT_OUTPUT_COST_PER_MTOK=25.00)
        assert run_ceiling_microdollars(self._task(0), settings) == 5_000_000

    def test_a_typical_run_says_nothing(self) -> None:
        # Measured median was 33,839 microdollars against a ~4.9M ceiling,
        # which is 0.7%. The warning must be silent here or it is noise.
        settings = Settings(AGENT_COSTLY_BUDGET_SHARE=0.05)
        assert is_costly(self._task(33_839), settings) is False

    def test_the_expensive_outlier_is_flagged(self) -> None:
        # Task 31 from the live data: 6 iterations, 323,332 microdollars
        # against a 180,517-token ceiling -- 7.16%, the only run of 13 over
        # the threshold.
        settings = Settings(AGENT_COSTLY_BUDGET_SHARE=0.05)
        assert is_costly(self._task(323_332, max_tokens=180_517), settings) is True

    def test_a_smaller_plan_trips_it_sooner(self) -> None:
        """The whole reason this is a share.

        The same spend on a run clamped to a tenth of the budget is a tenth
        of the way through a much smaller allowance, and the user on that
        plan is the one who needs telling.
        """
        settings = Settings(AGENT_COSTLY_BUDGET_SHARE=0.05)
        spend = 60_000
        assert is_costly(self._task(spend, max_tokens=200_000), settings) is False
        assert is_costly(self._task(spend, max_tokens=20_000), settings) is True

    def test_the_share_is_read_from_settings(self) -> None:
        # Against a literal 0.05 this passes without the setting being read,
        # which is how a config knob becomes decoration.
        task = self._task(500_000)
        assert is_costly(task, Settings(AGENT_COSTLY_BUDGET_SHARE=0.5)) is False
        assert is_costly(task, Settings(AGENT_COSTLY_BUDGET_SHARE=0.05)) is True

    def test_a_free_model_warns_about_nothing(self) -> None:
        # Priced at zero the ceiling is zero, and `cost >= 0` would otherwise
        # flag every run the moment it started.
        settings = Settings(AGENT_OUTPUT_COST_PER_MTOK=0.0)
        assert is_costly(self._task(0), settings) is False
