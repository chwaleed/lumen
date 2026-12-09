"""Which models a run may pick, and what picking one implies.

ONE row per model, carrying the price AND whether the model accepts a task
budget, because those are not two facts -- they are the same decision made
once. Kept apart they drift, and both directions of that drift have already
cost us:

- a model with a flag it does not deserve 400s on EVERY call, because
  `output_config.task_budget` and its beta header are rejected outright by a
  model that does not support them, and
- a model with the wrong price makes §6.1's daily cap untrue. `budget.py`
  prices the cap at the OUTPUT rate, so a Haiku run charged at Opus rates is
  clamped to a fifth of the tokens the user actually paid for.

The fallback for a model this table has never heard of is the deployment's
configured rates rather than a crash: `AGENT_MODEL` is a setting a deployer
can move, and a submit that 500s because of it would be worse than one priced
approximately. Task budgets fall back to UNSUPPORTED in the same case, which
is the safe direction -- omitting an advisory budget costs a little pacing,
sending an unsupported one costs the whole call.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from src.core.config import Settings


@dataclass(frozen=True)
class ModelSpec:
    """What one model costs, and what its request may carry."""

    input_cost_per_mtok: float
    output_cost_per_mtok: float
    # False means the beta header AND `output_config.task_budget` must both be
    # left off. Sending either to a model that does not support it is a 400 --
    # a failure no stub can catch, because a stub accepts any shape.
    supports_task_budget: bool


MODELS: dict[str, ModelSpec] = {
    "claude-opus-5": ModelSpec(5.00, 25.00, supports_task_budget=True),
    "claude-sonnet-5": ModelSpec(3.00, 15.00, supports_task_budget=False),
    "claude-haiku-4-5": ModelSpec(1.00, 5.00, supports_task_budget=False),
}

# What the panel sends when it sends nothing, and what the column backfills to.
DEFAULT_MODEL = "claude-opus-5"

# The wire type. Spelled out rather than derived from `MODELS`, because a
# `Literal` built at runtime is not a type a checker or an editor can read --
# `test_catalog.py` asserts the two agree so the duplication cannot drift.
ModelName = Literal["claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5"]


def spec_for(model: str | None, settings: Settings) -> ModelSpec:
    """This model's row, or the configured rates when there is no row.

    `None` means "no model in hand" and resolves to the settings too, so a
    caller that predates per-message models keeps exactly the behaviour it had.
    """
    known = MODELS.get(model or "")
    if known is not None:
        return known
    return ModelSpec(
        input_cost_per_mtok=settings.agent_input_cost_per_mtok,
        output_cost_per_mtok=settings.agent_output_cost_per_mtok,
        supports_task_budget=False,
    )


def settings_for_model(settings: Settings, model: str | None) -> Settings:
    """`settings` as this model sees them: its name and its prices, together.

    The worker runs one task under these, so everything downstream that reads
    `settings.agent_model` or either price -- the request builder, the per-turn
    cost write -- is already talking about the model the user picked. One call
    rather than three assignments, so the model cannot be set while a price is
    forgotten; that is the whole hazard this module exists for.
    """
    spec = spec_for(model, settings)
    return settings.model_copy(update={
        "agent_model": model or settings.agent_model,
        "agent_input_cost_per_mtok": spec.input_cost_per_mtok,
        "agent_output_cost_per_mtok": spec.output_cost_per_mtok,
    })
