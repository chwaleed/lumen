"""The per-model table: price and task-budget support, in one row.

The point of the table is that the two travel TOGETHER. A model added with a
price and no support flag is a guaranteed 400 on every call it makes, and a
model added with a flag and no price is a spend cap that silently prices a
Haiku run at Opus rates -- so the invariant is asserted here rather than left
to whoever adds the fourth model.
"""
from __future__ import annotations

from typing import get_args

from src.agent.catalog import (
    DEFAULT_MODEL,
    MODELS,
    ModelName,
    settings_for_model,
    spec_for,
)
from src.core.config import Settings


def _settings(**overrides) -> Settings:
    return Settings(database_url="sqlite://", **overrides)


class TestTable:
    def test_the_wire_literal_and_the_table_hold_the_same_models(self) -> None:
        """`TaskCreate.model` is this table, not a second list of names.

        A model accepted by the schema but absent from the table would be
        priced at the fallback rate and silently lose its task budget; one in
        the table that the schema rejects is unreachable. Either way the two
        drifting apart is the bug, so they are asserted equal.
        """
        assert set(get_args(ModelName)) == set(MODELS)

    def test_the_default_is_in_the_table(self) -> None:
        assert DEFAULT_MODEL in MODELS

    def test_the_published_rates(self) -> None:
        """Anthropic's list prices, per million tokens."""
        assert (MODELS["claude-opus-5"].input_cost_per_mtok,
                MODELS["claude-opus-5"].output_cost_per_mtok) == (5.00, 25.00)
        assert (MODELS["claude-sonnet-5"].input_cost_per_mtok,
                MODELS["claude-sonnet-5"].output_cost_per_mtok) == (3.00, 15.00)
        assert (MODELS["claude-haiku-4-5"].input_cost_per_mtok,
                MODELS["claude-haiku-4-5"].output_cost_per_mtok) == (1.00, 5.00)

    def test_only_opus_takes_a_task_budget(self) -> None:
        """Per Anthropic's support table. Sending one to the other two is a 400."""
        assert MODELS["claude-opus-5"].supports_task_budget is True
        assert MODELS["claude-sonnet-5"].supports_task_budget is False
        assert MODELS["claude-haiku-4-5"].supports_task_budget is False


class TestSpecFor:
    def test_a_known_model_comes_from_the_table(self) -> None:
        settings = _settings()

        assert spec_for("claude-haiku-4-5", settings).output_cost_per_mtok == 5.00

    def test_an_unknown_model_falls_back_to_the_settings(self) -> None:
        """A deployer's AGENT_MODEL we have never heard of must not 500.

        It is priced at the configured rates -- the only numbers available --
        rather than crashing a submit or a cost write.
        """
        settings = _settings(AGENT_INPUT_COST_PER_MTOK=2.0,
                             AGENT_OUTPUT_COST_PER_MTOK=11.0)

        spec = spec_for("claude-something-7", settings)

        assert spec.input_cost_per_mtok == 2.0
        assert spec.output_cost_per_mtok == 11.0

    def test_an_unknown_model_is_assumed_not_to_take_a_task_budget(self) -> None:
        """The safe direction: omitting an advisory budget costs pacing, and
        sending an unsupported one costs every call."""
        assert spec_for("claude-something-7", _settings()).supports_task_budget is False

    def test_no_model_means_the_configured_rates(self) -> None:
        """`None` is "whatever this deployment is configured for", so a caller
        that has no model in hand keeps the pre-table behaviour."""
        settings = _settings(AGENT_OUTPUT_COST_PER_MTOK=31.0)

        assert spec_for(None, settings).output_cost_per_mtok == 31.0


class TestSettingsForModel:
    def test_the_model_and_its_prices_move_together(self) -> None:
        """One call, three fields. The worker cannot set the model and forget
        the prices, which would bill a Haiku run at Opus rates."""
        settings = settings_for_model(_settings(), "claude-haiku-4-5")

        assert settings.agent_model == "claude-haiku-4-5"
        assert settings.agent_input_cost_per_mtok == 1.00
        assert settings.agent_output_cost_per_mtok == 5.00

    def test_everything_else_is_untouched(self) -> None:
        settings = _settings(AGENT_MAX_ITERATIONS=7)

        assert settings_for_model(settings, "claude-sonnet-5").agent_max_iterations == 7

    def test_an_unknown_model_keeps_the_configured_prices(self) -> None:
        settings = _settings(AGENT_OUTPUT_COST_PER_MTOK=31.0)

        copied = settings_for_model(settings, "claude-something-7")

        assert copied.agent_model == "claude-something-7"
        assert copied.agent_output_cost_per_mtok == 31.0
