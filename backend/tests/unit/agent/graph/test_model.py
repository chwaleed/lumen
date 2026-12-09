"""The model wrapper: refusal, whole content, cache placement, cost.

Four of these five tests cover a failure that is SILENT in production -- a
refusal read as an answer, a dropped compaction block, a cache that never
hits, a counter mapped onto the wrong column. None of them raises; each is
noticed weeks later as a bill, a stalled run, or a transcript that cannot be
replayed. That is why every one of them was mutation-checked rather than just
run green.

Nothing here constructs a real client: `call_model` is handed `StubModel` from
the harness, and `build_client` is only ever called with a Settings whose key
is None.
"""
from __future__ import annotations

import pytest

from src.agent.graph.model import (
    CACHE_BREAKPOINT_EVERY,
    build_client,
    call_model,
    cost_microdollars,
    with_cache_breakpoints,
)
from tests.unit.agent.graph.conftest import (
    StubModel,
    keyless_settings,
    stub_response,
)

# ---------------------------------------------------------------------------
# Helpers for the cache test.
# ---------------------------------------------------------------------------

# Long enough that fifteen of them are well past Opus 5's 512-token minimum
# cacheable prefix, because a breakpoint under that minimum silently caches
# nothing -- `cache_creation_input_tokens` is 0 with no error.
_PARAGRAPH = "Fix the undefined control sequence in chapters/intro.tex. " * 8


def _transcript_of(blocks: int) -> list[dict]:
    """A transcript carrying `blocks` content blocks, one per turn."""
    return [
        {
            "role": "user" if index % 2 == 0 else "assistant",
            "content": [{"type": "text", "text": f"{index}: {_PARAGRAPH}"}],
        }
        for index in range(blocks)
    ]


def _blocks(messages: list) -> list:
    """Every content block in the request, in request order."""
    return [block for message in messages for block in message["content"]]


def _tokens_before(messages: list, index: int) -> int:
    """A byte-based token estimate for the prefix up to and including `index`.

    An estimate and not a count, deliberately: the real figure comes from
    `client.beta.messages.count_tokens`, which is a network call, and the
    Global Constraints forbid one. Bytes are monotone in tokens, which is all
    a "the prefix is not tiny" assertion needs; the cache HIT itself is Gate 3
    evidence against the real key.
    """
    text = "".join(block.get("text", "") for block in _blocks(messages)[: index + 1])
    return len(text.encode("utf-8")) // 4


class TestCallModel:
    def test_a_refusal_is_detected_without_reading_content(self) -> None:
        """C4. A refusal halts readably rather than raising IndexError.

        `stop_details` is None here on purpose: it is populated only on a
        refusal and may be null even then, so code that detects a refusal by
        testing `stop_details` truthiness passes a happier fixture and fails
        this one. Opus 5 refuses with HTTP 200 and empty or partial content,
        so nothing may read `content[0]` unconditionally.
        """
        settings = keyless_settings()
        stub = StubModel([stub_response(stop_reason="refusal", stop_details=None)])

        result = call_model(stub, [], [], settings)

        assert result.refused is True
        assert result.text is None  # and no IndexError on content[0]
        assert result.content == []

    def test_content_is_appended_whole_including_an_empty_thinking_block(self) -> None:
        """C5. Every block survives, in order, empty thinking included.

        `thinking.display` defaults to "omitted" on Opus 5, so the realistic
        thinking block carries no prose. A filter like
        `[b for b in content if b.text]` passes every other test in this phase
        and fails only here -- and what it drops is compaction state, which is
        lost silently rather than with an error.
        """
        settings = keyless_settings()
        stub = StubModel([stub_response(text="hi", thinking=True)])

        result = call_model(stub, [], [], settings)

        assert [block.type for block in result.content] == ["thinking", "text"]
        assert result.text == "hi"

    def test_the_request_shape_is_what_opus_5_accepts(self) -> None:
        """C21. The request we build is the request we meant.

        The cheapest test in the phase, guarding the four shapes an
        implementer is most likely to reproduce from memory. Each is a 400 at
        runtime and invisible to a stub, which accepts anything -- so they are
        asserted ABSENT rather than trusted absent.
        """
        settings = keyless_settings()
        stub = StubModel([stub_response(text="ok")])

        call_model(stub, [], [], settings)

        sent = stub.calls[-1]
        assert sent["model"] == "claude-opus-5"
        assert sent["thinking"] == {"type": "adaptive"}
        assert sent["output_config"]["effort"] == settings.agent_effort
        for removed in ("budget_tokens", "temperature", "top_p", "top_k"):
            assert removed not in sent
        # Deliberately no max_tokens assertion. `>= agent_max_tokens_per_call`
        # is satisfied by equality, so it passes against every implementation
        # and discriminates nothing. The real constraint is a configuration
        # one: thinking is on by default on Opus 5 and max_tokens bounds
        # thinking plus text together, and because this phase skips streaming
        # the SDK raises on a non-streaming request it estimates will exceed
        # ~10 minutes. That belongs in the settings comment, not here.
        # Compaction is the reason this goes through the beta namespace at all;
        # the task budget rides alongside it. BOTH, as a set: they are
        # independent flags and dropping either is silent -- without the
        # compaction flag the server ignores `context_management`, and without
        # the budget flag it ignores `output_config.task_budget`.
        assert set(sent["betas"]) == {
            "compact-2026-01-12", "task-budgets-2026-03-13"}
        assert sent["context_management"] == {
            "edits": [{"type": "compact_20260112"}]
        }

    def test_all_four_counters_land_and_cost_is_derived(self) -> None:
        """C18, at the ModelResult level. The mapping, then the arithmetic.

        Priced with NON-DEFAULT settings. With the 5.00/25.00/1.25/0.10
        defaults this test passes identically against an implementation that
        ignores its `settings` argument and reads module constants, which is
        the one mistake Task 3 explicitly forbids -- a test that cannot
        distinguish the property it protects is not protecting it.
        """
        settings = keyless_settings(
            agent_input_cost_per_mtok=7.0,
            agent_output_cost_per_mtok=31.0,
            agent_cache_write_multiplier=2.0,
            agent_cache_read_multiplier=0.5,
        )
        stub = StubModel([stub_response(
            input_tokens=1000, cache_creation_input_tokens=2000,
            cache_read_input_tokens=3000, output_tokens=400)])

        result = call_model(stub, [], [], settings)

        # The API says cache_creation_INPUT_tokens; the row says
        # cache_creation_tokens. The names differ by one word and the wrong
        # mapping reads as zero cache activity for ever, with no error.
        assert (result.input_tokens, result.cache_creation_tokens,
                result.cache_read_tokens, result.output_tokens) == (
                    1000, 2000, 3000, 400)
        expected = round(
            (1000 * 7.0 + 2000 * 7.0 * 2.0 + 3000 * 7.0 * 0.5
             + 400 * 31.0) / 1_000_000 * 1_000_000)
        assert result.cost_microdollars == expected

    def test_cost_is_priced_from_the_settings_it_is_handed(self) -> None:
        # The same usage under two Settings must cost two different amounts;
        # otherwise `cost_microdollars` is reading constants, not its argument.
        usage = stub_response(input_tokens=1_000_000, output_tokens=0).usage
        cheap = cost_microdollars(usage, keyless_settings(
            agent_input_cost_per_mtok=1.0))
        dear = cost_microdollars(usage, keyless_settings(
            agent_input_cost_per_mtok=9.0))
        assert (cheap, dear) == (1_000_000, 9_000_000)


class TestCacheBreakpoints:
    def test_cache_breakpoints_respect_all_three_documented_limits(self) -> None:
        """C6. At least 2 and at most 4 markers, none more than 20 apart.

        The LOWER bound is the load-bearing half. `len(marked) <= 4` passes at
        zero markers, and `all(b - a <= 20 for a, b in zip(marked, marked[1:]))`
        is `all([])` -- vacuously true -- for any list of one or fewer. So an
        implementation marking a single block, or none at all, satisfied the
        upper bound and the lookback bound while placing no intermediate
        breakpoints, which is exactly the failure this guards: a turn
        appending many tool_use/tool_result pairs misses the cache with no
        error.
        """
        settings = keyless_settings()
        messages = _transcript_of(45)  # past the 20-block lookback, twice over

        sent = with_cache_breakpoints(messages, settings)

        marked = [i for i, b in enumerate(_blocks(sent)) if "cache_control" in b]
        assert len(marked) >= 2  # the half the first draft of this test lacked
        assert len(marked) <= 4  # the per-request max
        assert all(b - a <= 20 for a, b in zip(marked, marked[1:]))  # lookback
        # The last marker has to be reachable from the next turn's lookback.
        assert len(_blocks(sent)) - 1 - marked[-1] <= 20
        # Below 512 tokens on Opus 5 a breakpoint silently does nothing, so a
        # wrapper that marks a tiny prefix "has breakpoints" and no cache.
        assert _tokens_before(sent, marked[0]) >= 512

    def test_the_callers_transcript_is_not_marked_in_place(self) -> None:
        # The breakpoints move every turn. Marking the stored transcript would
        # leave last turn's markers behind, and four stale ones exhaust the
        # per-request maximum so this turn's placement silently does nothing.
        settings = keyless_settings()
        messages = _transcript_of(45)

        with_cache_breakpoints(messages, settings)

        assert all(
            "cache_control" not in block
            for block in _blocks(messages)
        )


class TestBuildClient:
    def test_a_missing_key_names_the_variable(self) -> None:
        """C19. The error has to say ANTHROPIC_API_KEY.

        Otherwise a missing key surfaces as an SDK AuthenticationError three
        frames down, at the first model call rather than at startup, with
        nothing in the message to act on.
        """
        with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
            build_client(keyless_settings())


class TestABreakpointNeverLandsOnThinking:
    """The 400 a replayed conversation produced:

        messages.1.content.0.thinking.cache_control:
        Extra inputs are not permitted

    A thinking block rejects `cache_control`, and thinking LEADS an assistant
    turn -- so a breakpoint landing on the first block of one hits it every
    time. Unreachable until conversations were replayed, because before that
    every run started at its own prompt and no earlier assistant turn was in
    `messages` to be marked.
    """

    def _marked(self, turns):
        return [
            block
            for turn in turns
            for block in turn["content"]
            if "cache_control" in block
        ]

    def test_a_thinking_block_is_never_marked(self) -> None:
        """Sized so a breakpoint lands ON the thinking block.

        Breakpoints are placed from the end every CACHE_BREAKPOINT_EVERY
        blocks, so a transcript of exactly that many + 1 puts one on index 0.
        Thinking goes there, which is the real 400's position
        (`messages.1.content.0.thinking`). A shorter transcript cannot
        discriminate: every breakpoint happens to land on markable content and
        the old code passes too.
        """
        settings = keyless_settings()
        messages = [
            {"role": "user", "content": "fix the margins"},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": ""},
                *(
                    {"type": "text", "text": f"line {n}"}
                    for n in range(CACHE_BREAKPOINT_EVERY)
                ),
            ]},
        ]

        turns = with_cache_breakpoints(messages, settings)

        for block in self._marked(turns):
            assert block["type"] not in ("thinking", "redacted_thinking")
        # And it still cached SOMETHING -- a fix that placed no breakpoints at
        # all would pass the assertion above while silently ending caching.
        assert self._marked(turns)

    def test_it_walks_back_to_the_text_below_the_thinking(self) -> None:
        # Backwards, not forwards: a breakpoint caches everything up to and
        # including its block, so moving it earlier shortens a valid prefix
        # while moving it later would cache content not yet sent.
        settings = keyless_settings()
        messages = [
            {"role": "assistant", "content": [
                {"type": "text", "text": "earlier"},
                {"type": "thinking", "thinking": ""},
            ]},
        ]

        turns = with_cache_breakpoints(messages, settings)

        assert turns[0]["content"][0]["cache_control"] == {"type": "ephemeral"}
        assert "cache_control" not in turns[0]["content"][1]

    def test_a_turn_of_nothing_but_thinking_marks_nothing(self) -> None:
        # No markable block anywhere: the request loses a cache hit, which is
        # the right trade against losing the whole call to a 400.
        settings = keyless_settings()
        messages = [
            {"role": "assistant", "content": [{"type": "thinking", "thinking": ""}]},
        ]

        turns = with_cache_breakpoints(messages, settings)

        assert self._marked(turns) == []


class TestCompactionIsGatedLikeEverythingElse:
    """Haiku 4.5 answers compaction with a 400:

        'claude-haiku-4-5-20251001' does not support the 'compact_20260112'
        context management strategy.

    Compaction had been unconditional since Phase 3, which is why it was the
    capability nobody thought to gate when the model picker landed -- the
    other three were added to the catalog and this one was already there,
    always on, looking like part of the furniture.
    """

    def _request(self, model: str) -> dict:
        settings = keyless_settings(AGENT_MODEL=model)
        stub = StubModel([stub_response(text="done")])
        call_model(stub, [{"role": "user", "content": "hi"}], [], settings)
        return stub.calls[-1]

    def test_a_model_without_compaction_sends_neither_half(self) -> None:
        sent = self._request("claude-haiku-4-5")
        assert "context_management" not in sent
        assert "compact-2026-01-12" not in sent.get("betas", [])

    def test_a_model_with_compaction_still_sends_both(self) -> None:
        # The gate must not simply switch compaction off for everyone: that
        # would pass the test above while silently ending compaction.
        sent = self._request("claude-opus-5")
        assert sent["context_management"] == {
            "edits": [{"type": "compact_20260112"}]
        }
        assert "compact-2026-01-12" in sent["betas"]
