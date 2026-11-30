"""The harness itself, where it carries logic a later task would inherit silently.

Not a test of pytest. Each of these pins a property the other nine tasks are
going to assume without re-checking: the stub's refusal to invent a response,
the shape of an omitted thinking block, and the fact that importing the agent
package needs no model key.
"""
from __future__ import annotations

import pytest
from sqlmodel import Session

from src.agent.tools import read_log
from tests.unit.agent.graph.conftest import (
    StubModel,
    count_compile_jobs,
    keyless_settings,
    stub_response,
    task_with,
    tool_steps_for,
)


class TestTheStub:
    def test_an_unscripted_call_raises(self) -> None:
        # A stub that invents a response when the script runs out turns "the
        # graph looped once more than we expected" into a passing test.
        stub = StubModel([stub_response(text="done")])
        stub.beta.messages.create(model="claude-opus-5", messages=[])
        with pytest.raises(AssertionError, match="looped further"):
            stub.beta.messages.create(model="claude-opus-5", messages=[])

    def test_every_request_is_recorded(self) -> None:
        # The tests that assert on cache_control placement and max_tokens
        # headroom read this list. Without it they would have nothing but the
        # stub's own return values, which prove nothing about the request.
        stub = StubModel([stub_response(text="a"), stub_response(text="b")])
        stub.beta.messages.create(model="claude-opus-5", max_tokens=16_000)
        stub.beta.messages.create(model="claude-opus-5", max_tokens=99)
        assert [call["max_tokens"] for call in stub.calls] == [16_000, 99]

    def test_the_thinking_block_carries_no_text(self) -> None:
        # `thinking.display` defaults to "omitted" on Opus 5: the block still
        # arrives, with empty text. A prose-filled block is a shape production
        # never returns, so a filter that drops the empty ones would pass
        # against it and then drop every real one.
        block, = stub_response(thinking=True).content
        assert block.type == "thinking"
        assert block.thinking == ""

    def test_a_refusal_leaves_stop_details_none(self) -> None:
        # The API populates `stop_details` only on a refusal and may leave it
        # null even then, and the refusal itself arrives as HTTP 200. So the
        # graph has to branch on `stop_reason`; never on the truthiness of
        # `stop_details`.
        refused = stub_response(stop_reason="refusal")
        assert refused.stop_reason == "refusal"
        assert refused.stop_details is None

    def test_the_usage_fields_keep_the_api_spelling(self) -> None:
        # The API returns `cache_creation_input_tokens`; the step column is
        # called `cache_creation_tokens`. The names differ by `_input`, and
        # mapping the wrong pair reads as zero cache activity for ever with no
        # error -- so the stub must not quietly use the column's spelling.
        usage = stub_response(input_tokens=1, cache_creation_input_tokens=2,
                              cache_read_input_tokens=3, output_tokens=4).usage
        assert (usage.input_tokens, usage.cache_creation_input_tokens,
                usage.cache_read_input_tokens, usage.output_tokens) == (1, 2, 3, 4)


class TestTheNoKeyPath:
    def test_the_package_imports_without_a_key(self) -> None:
        # 591 tests import this package with no key, so the key has to stay
        # optional on Settings. Required for the agent worker only.
        import src.agent  # noqa: F401
        import src.agent.tools  # noqa: F401
        import src.agent.tools.base  # noqa: F401

        assert keyless_settings().anthropic_api_key is None

    def test_the_absence_is_real_and_not_an_unset_variable(self, monkeypatch) -> None:
        # The assertion above is only worth anything if `keyless_settings`
        # actually suppresses .env. `env -u ANTHROPIC_API_KEY` does not:
        # pydantic-settings reads env_file whether or not the variable is in
        # the environment, so that form is a green test asserting nothing.
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-be-read")
        assert keyless_settings().anthropic_api_key is None
        # And the required fields really do have to be passed, which is why
        # `_env_file=None` alone is not the helper.
        assert keyless_settings().s3_bucket_name == "test"

    def test_an_override_still_reaches_settings(self) -> None:
        assert keyless_settings(agent_max_iterations=3).agent_max_iterations == 3


class TestTheFixtures:
    def test_a_fresh_run_has_done_nothing(self, graph_ctx) -> None:
        # Every ceiling and counter test starts from here, so "fresh" has to
        # mean fresh: a pre-seeded compile would silently make each of them
        # start one compile in.
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task = task_with(session)
            assert (task.iterations_used, task.compiles_used) == (0, 0)
            assert count_compile_jobs(session, task_id) == 0
            assert tool_steps_for(session, task_id) == []

    def test_task_with_tightens_a_ceiling_in_place(self, graph_ctx) -> None:
        # In place, not as a second row: the partial unique index allows one
        # active task per project, so inserting would pass here and fail on
        # Postgres.
        ctx, engine, task_id = graph_ctx
        with Session(engine) as session:
            task = task_with(session, max_iterations=2)
            assert task.id == task_id
            assert task.max_iterations == 2

    def test_the_compiled_fixture_adds_exactly_one_job(self, compiled_graph_ctx) -> None:
        ctx, engine, task_id = compiled_graph_ctx
        with Session(engine) as session:
            assert count_compile_jobs(session, task_id) == 1
            # And the task row agrees with the job table.
            assert task_with(session).compiles_used == 1

    def test_read_log_finds_a_diagnostic(self, compiled_graph_ctx) -> None:
        """The fixture's log has to parse, or every read_log test is vacuous.

        An empty diagnostics list is also what a missing or unreadable log
        produces, so a fixture whose log parses to nothing would let a broken
        `read_log` pass.
        """
        ctx, engine, task_id = compiled_graph_ctx
        diagnostics = read_log(ctx)

        assert diagnostics
        with Session(engine) as session:
            step, = tool_steps_for(session, task_id)
        assert step.tool_output["diagnostics"] == len(diagnostics)
