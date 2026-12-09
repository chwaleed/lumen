"""The spend cap: per user, rolling 24 hours -- design.md §6.1.

Every ceiling on an `agent_tasks` row is PER RUN, and the active-task lock is
PER PROJECT, so a user with ten projects gets ten concurrent runs and ten times
the budget. The per-run ceilings therefore bound nothing in aggregate, which
makes this module the only thing in the system that bounds total spend.

It does it in two places at once, and the second is the one that matters:

- a 429 at submit when there is not enough left to be worth starting, and
- a CLAMP on the run's own snapshotted `max_tokens` when there is.

Without the clamp, a run admitted under a $5 cap still carries the default 2M
token ceiling and can spend roughly $18 getting there -- so the cap would be
advisory. §3.1 already snapshots the ceilings at submit, so clamping costs
nothing extra.

Priced at the OUTPUT rate OF THE MODEL IN QUESTION throughout -- the one being
submitted for the clamp, the one on the row for a finished run. A single
hardcoded rate would make the cap untrue the moment a user picked a cheaper
model: the spend is real either way, but the clamp derived from it would cut
the run to a fraction of the tokens that spend actually buys.

The output rate, not the input one. That is the conservative direction:
output is the dearer rate, so a run billed partly at input and cache-read rates
can only under-spend its clamped ceiling, never over-spend it.

Per user and not per project, because per project is the boundary the attack
walks around -- one project per run, and the cap multiplies.

It sums every AI spend path, not only runs: `agent_tasks` for a run and
`agent_quick_edits` for a one-shot edit, which creates no task and would
otherwise spend from nothing. A path this module cannot see is uncapped by
construction, so adding one means adding it to `spent_microdollars`.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func
from sqlmodel import Session, select

from src.agent.catalog import spec_for
from src.agent.models import AgentQuickEdit, AgentTask
from src.core.config import Settings
from src.core.security import utc_now

# Rolling, not calendar: a daily reset at midnight is a window a user can spend
# twice in five minutes.
WINDOW = timedelta(hours=24)


@dataclass(frozen=True)
class Budget:
    """What this user has left, and the ceiling a new run may start under."""

    spent: int
    remaining: int
    max_tokens: int


def spent_microdollars(session: Session, user_id: int) -> int:
    """This user's AI spend over the window, summed across every project.

    EVERY path to the model, not just runs. The cap is only a cap if it sums
    all of them: a one-shot quick edit creates no `agent_tasks` row, so summing
    that table alone would leave a route that spends roughly $0.06 a call
    completely uncounted -- the same attack §6.1 exists to prevent, reached
    without submitting a task. Any future path that calls a model has to be
    added here too, and that is the whole point of this function being the one
    place the number comes from.

    `created_at` is the window's clock: a task is charged to when it was
    submitted, which is the only one of its three timestamps every row has, and
    a quick edit has nothing else.
    """
    tasks = session.exec(
        select(func.coalesce(func.sum(AgentTask.cost_microdollars), 0)).where(
            AgentTask.user_id == user_id,
            AgentTask.created_at >= utc_now() - WINDOW,
        )
    ).one()
    # A second SELECT rather than a UNION or an outer join: two sums of two
    # tables add up in Python without either query having to know the other's
    # shape, and the row counts here are per user per day.
    quick_edits = session.exec(
        select(func.coalesce(func.sum(AgentQuickEdit.cost_microdollars), 0)).where(
            AgentQuickEdit.user_id == user_id,
            AgentQuickEdit.created_at >= utc_now() - WINDOW,
        )
    ).one()
    return tasks + quick_edits


def clamp(spent: int, settings: Settings, model: str | None = None) -> Budget:
    """§6.1's arithmetic, verbatim, with no database in it.

    At $25 per million output tokens one output token costs 25 microdollars, so
    dividing what is left by that price is the number of tokens this user can
    still afford.

    `model` is the model being SUBMITTED, and its rate is the one that matters:
    $5 buys 200,000 Opus tokens and a million Haiku ones. Priced at Opus rates
    a Haiku run would be clamped to a fifth of what the user had actually paid
    for -- the cap still holding, but binding five times harder than it says.
    `None` keeps the configured rate, so a caller with no model in hand behaves
    exactly as it did before there was a picker.
    """
    remaining = max(0, settings.agent_user_cost_cap_microdollars - spent)
    # µ$ per token. Rounded because the cap is an integer count of
    # microdollars and a fractional price would make `affordable` claim
    # precision the counters do not have.
    per_token = round(spec_for(model, settings).output_cost_per_mtok)
    if per_token <= 0:
        # A free model priced at zero: there is no spend to cap, and dividing
        # by it would be a 500 on a submit that should have worked.
        return Budget(spent=spent, remaining=remaining,
                      max_tokens=settings.agent_max_tokens)
    affordable = remaining // per_token
    return Budget(spent=spent, remaining=remaining,
                  max_tokens=min(settings.agent_max_tokens, affordable))


def user_budget(session: Session, user_id: int, settings: Settings,
                model: str | None = None) -> Budget:
    """The clamp applied to what this user has actually spent.

    The spend summed here is already priced per run, so a window holding runs
    of three different models is plain addition. Only the CEILING depends on
    `model`, because that is a question about the run being started now.
    """
    return clamp(spent_microdollars(session, user_id), settings, model)


def run_ceiling_microdollars(task: AgentTask, settings: Settings) -> int:
    """The most this run could ever cost, from the row alone.

    `max_tokens` is the snapshotted token ceiling and this module prices
    everything at the OUTPUT rate, so the product is a true upper bound:
    whatever mix of input, cache and output the run actually bills at, it can
    only come in under this. No second query, and no inverting the clamp --
    which would be wrong whenever `agent_max_tokens` was the binding half of
    its `min()` rather than what the user could afford.

    The rate comes from the model ON THE ROW, not from settings: a run is
    polled and reviewed long after it started, the picker has moved on by
    then, and a thread holds messages of several models at once.
    """
    return task.max_tokens * round(spec_for(task.model, settings).output_cost_per_mtok)


def is_costly(task: AgentTask, settings: Settings) -> bool:
    """Whether this run has spent enough of its ceiling to be worth saying so.

    Relative to the run's OWN ceiling rather than to a figure in
    microdollars, so the warning keeps meaning the same thing across plans: a
    free tier with a smaller cap gets a proportionally smaller ceiling at
    submit, and so trips this sooner, which is the behaviour a user on that
    tier needs.

    Returns a bool and the API ships only the bool. The cost itself stays
    server-side, so the panel can warn without putting a price in front of
    someone who was never meant to see one.
    """
    ceiling = run_ceiling_microdollars(task, settings)
    if ceiling <= 0:
        # A free model, or a run clamped to nothing. There is no budget to
        # spend a share of, so nothing to warn about.
        return False
    return task.cost_microdollars >= ceiling * settings.agent_costly_budget_share
