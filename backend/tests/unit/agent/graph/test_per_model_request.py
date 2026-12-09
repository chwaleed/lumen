"""Every optional parameter, gated per model, asserted on the BUILT REQUEST.

The three models we offer agree on NONE of the optional fields, and the ones
they reject they reject with a 400 rather than ignoring:

    model             thinking    effort   task_budget
    claude-opus-5     adaptive    yes      yes
    claude-sonnet-5   adaptive    yes      NO
    claude-haiku-4-5  NONE        NO       NO

So every test here reads `stub.calls[-1]` -- the kwargs the wrapper actually
handed the client -- and asserts what is PRESENT and what is ABSENT. Nothing
here asserts on state, because a stub accepts any shape: a field computed
correctly and then never sent passes a state check, and a field sent to a
model that rejects it fails only against the real API. That exact class of bug
-- a request field a model rejects -- has shipped in this feature before and
cost a release blocker, which is why absence is asserted explicitly rather
than left to "the test didn't mention it".

`_sent(model)` goes through `settings_for_model`, the same call the worker
makes, so these tests exercise the production path from a stored model name to
a request rather than a hand-built Settings.
"""
from __future__ import annotations

from src.agent.catalog import settings_for_model
from src.agent.graph.model import (
    COMPACTION_BETA,
    TASK_BUDGET_BETA,
    call_model,
)
from tests.unit.agent.graph.conftest import (
    StubModel,
    keyless_settings,
    stub_response,
)


def _sent(model: str, **overrides) -> dict:
    """The kwargs one `call_model` handed the client, for `model`."""
    settings = settings_for_model(keyless_settings(**overrides), model)
    stub = StubModel([stub_response(text="ok")])

    call_model(stub, [], [], settings, task_budget=64_000)

    return stub.calls[-1]


class TestOpus5:
    """The only model that takes all three."""

    def test_it_takes_thinking_effort_and_a_task_budget(self) -> None:
        sent = _sent("claude-opus-5", agent_effort="medium")

        assert sent["model"] == "claude-opus-5"
        assert sent["thinking"] == {"type": "adaptive"}
        assert sent["output_config"]["effort"] == "medium"
        assert sent["output_config"]["task_budget"] == {
            "type": "tokens", "total": 64_000}
        assert set(sent["betas"]) == {COMPACTION_BETA, TASK_BUDGET_BETA}


class TestSonnet5:
    """Thinking and effort, but NO task budget."""

    def test_it_takes_thinking_and_effort(self) -> None:
        sent = _sent("claude-sonnet-5", agent_effort="medium")

        assert sent["model"] == "claude-sonnet-5"
        assert sent["thinking"] == {"type": "adaptive"}
        assert sent["output_config"]["effort"] == "medium"

    def test_the_task_budget_and_its_beta_are_both_absent(self) -> None:
        """BOTH halves, because half the pair is still a rejected request.

        The field without the header is silently ignored; the header without
        the field is a 400. Dropping only one of them is the mistake this
        asserts against.
        """
        sent = _sent("claude-sonnet-5")

        assert "task_budget" not in sent["output_config"]
        assert sent["betas"] == [COMPACTION_BETA]
        assert TASK_BUDGET_BETA not in sent["betas"]


class TestHaiku45:
    """None of the three. `thinking` is the sharp one: `adaptive` is a 400."""

    def test_thinking_is_absent_entirely(self) -> None:
        """ABSENT, not set to something quieter.

        There is no value of `thinking` that Haiku 4.5 accepts -- `adaptive`
        is a 400 and `disabled` is a parameter it never had -- so the only
        correct request is one with no such key.
        """
        sent = _sent("claude-haiku-4-5")

        assert "thinking" not in sent

    def test_output_config_is_absent_entirely(self) -> None:
        """Not an empty dict: it takes neither of the two things that go in it.

        Sending `output_config={}` would be a request shape nothing asked for,
        and an empty `effort` key is what a half-done gate leaves behind.
        """
        sent = _sent("claude-haiku-4-5", agent_effort="medium")

        assert "output_config" not in sent

    def test_the_task_budget_beta_is_absent(self) -> None:
        sent = _sent("claude-haiku-4-5")

        assert sent["betas"] == [COMPACTION_BETA]


class TestEveryModel:
    """What does not vary, so a gate cannot take it out with it."""

    def test_compaction_survives_on_all_three(self) -> None:
        """The feature the rest of this work exists to preserve.

        Gating the task budget's beta must not drop compaction's: they are
        independent, and losing compaction would turn server-side history
        management off with every budget test still green.
        """
        for model in ("claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5"):
            sent = _sent(model)

            assert COMPACTION_BETA in sent["betas"], model
            assert sent["context_management"] == {
                "edits": [{"type": "compact_20260112"}]}, model

    def test_the_banned_parameters_are_absent_on_all_three(self) -> None:
        """`budget_tokens` and the sampling knobs are 400s generation-wide.

        Not gated per model -- there is no row that accepts them -- so they
        are asserted here rather than in a per-model class.
        """
        for model in ("claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5"):
            sent = _sent(model)

            assert "temperature" not in sent, model
            assert "top_p" not in sent, model
            assert "top_k" not in sent, model
            assert "budget_tokens" not in sent.get("thinking", {}), model

    def test_an_unknown_model_sends_the_minimal_legal_request(self) -> None:
        """`AGENT_MODEL` is a setting a deployer can move off the table.

        Every optional field falls back to UNSUPPORTED, which is the safe
        direction: an omitted field costs a little depth or pacing, an
        unsupported one costs the whole call. A deployment pointed at a model
        this table has never heard of still gets a request that can succeed.
        """
        sent = _sent("claude-something-7")

        assert sent["model"] == "claude-something-7"
        assert "thinking" not in sent
        assert "output_config" not in sent
        assert sent["betas"] == [COMPACTION_BETA]
