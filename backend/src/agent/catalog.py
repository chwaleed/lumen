"""Which models a run may pick, and what picking one implies.

ONE row per model, carrying the price AND every optional request field the
model will accept, because those are not separate facts -- they are the same
decision made once. Kept apart they drift, and both directions of that drift
have already cost us:

- a model with a flag it does not deserve 400s on EVERY call, because
  `thinking`, `output_config.effort`, `output_config.task_budget` and the task
  budget's beta header are each rejected outright by a model that does not
  support them, and
- a model with the wrong price makes §6.1's daily cap untrue. `budget.py`
  prices the cap at the OUTPUT rate, so a Haiku run charged at Opus rates is
  clamped to a fifth of the tokens the user actually paid for.

The three models we offer differ on EVERY optional parameter, not just one, so
there is no field here that could be hoisted back out to a constant:

    model             thinking    effort   task_budget   in/out $ per MTok
    claude-opus-5     adaptive    yes      yes           5.00 / 25.00
    claude-sonnet-5   adaptive    yes      NO            3.00 / 15.00
    claude-haiku-4-5  NONE        NO       NO            1.00 /  5.00

Haiku 4.5 is the sharp one: `{"type": "adaptive"}` is not merely ignored there,
it is a 400, so the field has to be ABSENT rather than set to something
quieter. That is why `thinking` is stored as the literal value to send -- or
`None` meaning omit -- instead of as a flag plus a mapping somewhere else.

The fallback for a model this table has never heard of is the deployment's
configured rates rather than a crash: `AGENT_MODEL` is a setting a deployer
can move, and a submit that 500s because of it would be worse than one priced
approximately. Every optional field falls back to UNSUPPORTED in the same
case, which is the safe direction -- an omitted field costs a little pacing or
depth, an unsupported one costs the whole call.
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
    # False means `output_config.effort` must be left off. The depth then falls
    # back to the model's own default, which is the only thing on offer.
    supports_effort: bool
    # False means the compaction beta AND `context_management` must both be
    # left off. Compaction had been unconditional since Phase 3, which is
    # exactly why it was the capability nobody thought to gate: Haiku 4.5
    # answers it with "'claude-haiku-4-5-20251001' does not support the
    # 'compact_20260112' context management strategy." The run then has no
    # compaction at all, so a long thread on this model grows until it hits
    # the context window rather than being summarised.
    supports_compaction: bool
    # The literal value for the request's `thinking` field, or None meaning
    # SEND NO SUCH FIELD. `None` is not "thinking off" expressed as a value --
    # there is no value that expresses it on Haiku 4.5, where `adaptive` is a
    # 400 and `{"type": "disabled"}` is a parameter the model never had.
    thinking: dict | None


MODELS: dict[str, ModelSpec] = {
    "claude-opus-5": ModelSpec(
        5.00, 25.00, supports_task_budget=True, supports_effort=True,
        supports_compaction=True, thinking={"type": "adaptive"}),
    "claude-sonnet-5": ModelSpec(
        3.00, 15.00, supports_task_budget=False, supports_effort=True,
        supports_compaction=True, thinking={"type": "adaptive"}),
    "claude-haiku-4-5": ModelSpec(
        1.00, 5.00, supports_task_budget=False, supports_effort=False,
        supports_compaction=False, thinking=None),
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
        supports_effort=False,
        supports_compaction=False,
        thinking=None,
    )


def request_options(spec: ModelSpec, *, effort: str,
                    task_budget: int | None = None) -> dict:
    """The optional fields this model's request may carry, ready to `**` in.

    The ONE place a row is turned into request shape, so the two call sites --
    the graph's turn and the quick edit's single call -- cannot disagree about
    which fields a model accepts. Both send `thinking` and `effort`; only the
    graph has a task budget, which is why that argument is optional rather
    than a second function.

    Returns the fields to ADD, never a field set to a disabling value. A key
    that is absent and a key set to something inert are not the same request:
    Haiku 4.5 rejects `thinking` whatever its value, and `output_config` is
    left out entirely rather than sent empty when a model takes neither of the
    two things that go in it.
    """
    output_config = {}
    if spec.supports_effort:
        output_config["effort"] = effort
    if spec.supports_task_budget and task_budget is not None:
        output_config["task_budget"] = {"type": "tokens", "total": task_budget}

    options: dict = {}
    if spec.thinking is not None:
        # Copied, because the row is a module-level constant shared by every
        # request and the SDK is handed this dict directly.
        options["thinking"] = dict(spec.thinking)
    if output_config:
        options["output_config"] = output_config
    return options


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
