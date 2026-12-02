"""The request must CONTAIN what the model needs, not just omit what 400s.

This file exists because of a gap, and the gap is the lesson. C21 inspects the
built request and asserts that `budget_tokens`, `temperature`, `top_p` and
`top_k` are absent -- each a 400 on Opus 5. It passed from the day it was
written. Meanwhile `plan` defaulted `tools` to `[]` and never sent `system`, so
a production run would have reached a model that had been told no tool existed
and given no instructions, and the entire suite stayed green.

Absence assertions are cheap and catch the class of mistake where you add
something wrong. Presence assertions catch the class where you never wired
something at all -- which, under a stub that accepts any request, is the only
class a test can catch. Everything here is a presence assertion.
"""
from __future__ import annotations

import inspect
import json

from src.agent.graph.act import TOOL_REGISTRY
from src.agent.graph.plan import plan
from src.agent.graph.prompts import SYSTEM_PROMPT
from src.agent.graph.tool_specs import TOOL_SPECS
from tests.unit.agent.graph.conftest import StubModel, stub_response

# `ctx` and `settings` are the harness's, never the model's: `ctx` is how a
# tool reaches the database, and `settings` is deliberately not overridable
# per call -- `act` passes neither.
_NOT_MODEL_FACING = {"ctx", "settings"}


def _state(task_id: int) -> dict:
    return {
        "task_id": task_id, "iteration": 0, "messages": [],
        "pending_tool_calls": [], "tool_results": [], "halt_reason": None,
        "summary": None, "stalls": 0, "remaining_steps": 8,
    }


class TestTheRequestCarriesWhatTheModelNeeds:
    def test_the_request_declares_every_tool(self, graph_ctx) -> None:
        # The test that was missing. A `tools` list defaulting to [] is a
        # model that cannot act, and no stub will ever complain about it.
        ctx, _engine, task_id = graph_ctx
        stub = StubModel([stub_response(text="done")])

        plan(_state(task_id), ctx, client=stub)

        sent = stub.calls[-1]
        assert {tool["name"] for tool in sent["tools"]} == set(TOOL_REGISTRY)

    def test_the_request_carries_the_system_prompt(self, graph_ctx) -> None:
        # `SYSTEM_PROMPT` was a frozen constant that nothing sent, so the
        # frozen-prefix cache argument was being made about text the API
        # never saw.
        ctx, _engine, task_id = graph_ctx
        stub = StubModel([stub_response(text="done")])

        plan(_state(task_id), ctx, client=stub)

        system = stub.calls[-1]["system"]
        assert any(SYSTEM_PROMPT == block["text"] for block in system)

    def test_the_prompt_says_main_tex_already_exists(self) -> None:
        """Agents kept calling `write_file` on `main.tex` and burning a turn on
        "'main.tex' already exists. Use edit_file to change it".

        `create_default_project_files` creates `main.tex` unconditionally for
        every project (`src/file_entries/service.py:34`), so the agent can be
        told this as a fact rather than discovering it per run. Asserted on the
        prompt text because that is the only place the knowledge lives -- there
        is no code path to exercise.

        Deliberately NOT asserted for `references.bib`: that one is created
        only for the `academic` template, so the same sentence about it would
        be false on every other project.
        """
        assert "`main.tex` ALWAYS exists" in SYSTEM_PROMPT
        # And why, so the fact is actionable rather than trivia.
        assert "fails on a path that already exists" in SYSTEM_PROMPT

    def test_the_system_block_is_cached(self, graph_ctx) -> None:
        # `tools` and `system` render ahead of every message, so this is the
        # most valuable breakpoint in the request: the prefix is identical on
        # every call of every run.
        ctx, _engine, task_id = graph_ctx
        stub = StubModel([stub_response(text="done")])

        plan(_state(task_id), ctx, client=stub)

        system = stub.calls[-1]["system"]
        assert any("cache_control" in block for block in system)


class TestTheSpecsMatchTheTools:
    def test_every_registered_tool_has_a_spec_and_vice_versa(self) -> None:
        # Correspondence in BOTH directions. A tool with no spec is
        # uncallable; a spec with no tool is a name the model will be told
        # about and then refused on, which `act` reports as "no tool called".
        assert {spec["name"] for spec in TOOL_SPECS} == set(TOOL_REGISTRY)

    def test_no_spec_invents_or_omits_a_parameter(self) -> None:
        """Each schema is checked against the real signature.

        A spec is the one piece of this phase a stub cannot validate: the
        model is the only consumer, so a misspelled property name produces a
        TypeError at call time in production and nothing at all in the suite.
        `act` turns that into an error result rather than a crash, which is
        correct and also means it would never be noticed.
        """
        for spec in TOOL_SPECS:
            signature = inspect.signature(TOOL_REGISTRY[spec["name"]])
            accepted = {
                name for name, parameter in signature.parameters.items()
                if name not in _NOT_MODEL_FACING
                and parameter.kind is not inspect.Parameter.VAR_KEYWORD
            }
            declared = set(spec["input_schema"]["properties"])
            assert declared <= accepted, (
                f"{spec['name']} declares {declared - accepted}, which the "
                f"tool does not accept")
            required = set(spec["input_schema"].get("required", []))
            mandatory = {
                name for name, parameter in signature.parameters.items()
                if name not in _NOT_MODEL_FACING
                and parameter.default is inspect.Parameter.empty
                and parameter.kind is not inspect.Parameter.VAR_KEYWORD
            }
            assert required == mandatory, (
                f"{spec['name']} requires {required}, the tool requires "
                f"{mandatory}")

    def test_every_spec_says_when_to_call_it(self) -> None:
        # Prescriptive descriptions measurably move a recent model's
        # should-call rate, and these are the only guidance it gets about
        # nine tools whose costs differ by orders of magnitude.
        for spec in TOOL_SPECS:
            assert len(spec["description"]) > 80, spec["name"]
            assert spec["input_schema"]["type"] == "object"

    def test_the_cached_prefix_clears_the_512_token_minimum(self) -> None:
        """Below Opus 5's minimum a breakpoint caches NOTHING, silently.

        `cache_creation_input_tokens` comes back 0 with no error, so the only
        symptom is a bill. SYSTEM_PROMPT alone is ~568 tokens -- over, but
        close enough that trimming a paragraph would drop it under. Sending
        the tool specs on the same prefix puts it near 1,800, and this asserts
        the margin so a future edit to either one fails loudly instead.

        A byte estimate, not count_tokens: that is a network call, and the
        Global Constraints forbid one. Bytes are monotone in tokens, which is
        all a floor needs.
        """
        prefix = len(SYSTEM_PROMPT.encode()) + len(json.dumps(TOOL_SPECS).encode())
        assert prefix / 4 > 1024

    def test_no_schema_uses_a_construct_draft_2020_12_rejects(self) -> None:
        """The real run's first finding, and nothing here could see it.

        `search`'s `scope` used `"items": [schemaA, schemaB]` -- draft-04's
        tuple syntax. Under draft 2020-12 `items` must be a SINGLE schema and
        tuples use `prefixItems`, so the API rejected the request with
        "tools.3.custom.input_schema: JSON schema is invalid".

        The blast radius is what makes this worth its own test: the rejection
        is per-REQUEST, not per-tool, so one malformed schema made every tool
        call in the system impossible. A stub cannot catch it -- it does not
        validate what it is handed -- and the signature check above passes,
        because the property name was right and only its shape was wrong.

        Walks nested schemas, since the offending key was two levels down
        inside a property.
        """
        def walk(node, path):
            if isinstance(node, dict):
                if isinstance(node.get("items"), list):
                    raise AssertionError(
                        f"{path}: `items` is a list (draft-04 tuple form). "
                        f"Draft 2020-12 wants `prefixItems`.")
                for key, value in node.items():
                    walk(value, f"{path}.{key}")
            elif isinstance(node, list):
                for index, value in enumerate(node):
                    walk(value, f"{path}[{index}]")

        for spec in TOOL_SPECS:
            walk(spec["input_schema"], spec["name"])
