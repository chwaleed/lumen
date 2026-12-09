"""The one-shot edit call: what it sends, and what it refuses to return.

No database and no key. `StubModel` / `stub_response` come from the graph
harness by IMPORT rather than as fixtures -- pytest conftest scoping is
per-directory, so nothing in `graph/conftest.py` is visible from here.

The stub is shaped for the graph's `client.beta.messages.create`; a quick edit
needs no beta (no compaction, no tools), so `_client` puts the same stub behind
a plain `.messages`. One line, and the scripted-responses-and-recorded-calls
behaviour is still the harness's rather than a second invention.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import Session

from src.agent.budget import clamp, spent_microdollars, user_budget
from src.agent.models import TASK_COMPLETED, AgentQuickEdit, AgentTask
from src.agent.quick_edit import (
    EFFORT,
    EMPTY,
    MIN_MAX_TOKENS,
    REFUSED,
    SYSTEM_PROMPT,
    TRUNCATED,
    SelectionTooLarge,
    max_tokens_for,
    quick_edit,
)
from src.auth.models import User
from src.auth.utils import hash_password
from src.core.config import Settings
from src.core.security import utc_now
from src.db.session import _engines, get_engine, init_db
from src.projects.models import Project
from tests.unit.agent.graph.conftest import StubModel, stub_response

SELECTION = "    The results was good, and the data were analysed.\n"
INSTRUCTION = "fix the subject-verb agreement"


def settings(**overrides) -> Settings:
    return Settings(database_url="sqlite://", **overrides)


@pytest.fixture()
def fx(tmp_path: Path):
    """A user with a project, on a migrated throwaway database.

    `init_db` rather than `create_all`: the table is created by its Alembic
    revision, so a test that passes here is a test the deploy will reproduce.
    """
    url = f"sqlite:///{(tmp_path / 'quick-edit.db').as_posix()}"
    config = Settings(database_url=url)
    init_db(config)
    engine = get_engine(config)
    with Session(engine) as session:
        user = User(name="Q", email="quick@example.com",
                    password_hash=hash_password("password123"))
        session.add(user)
        session.commit()
        session.refresh(user)
        project = Project(name="thesis", user_id=user.id)
        session.add(project)
        session.commit()
        session.refresh(project)
        yield config, engine, user.id, project.id
    _engines.pop(url, None)
    engine.dispose()


def _client(*responses):
    """(client, stub) -- the stub records every request it was handed."""
    stub = StubModel(list(responses))
    return SimpleNamespace(messages=stub), stub


class TestTheRequest:
    def test_the_prompt_carries_the_selection_and_the_instruction(self) -> None:
        """Both halves, verbatim. The selection goes in byte for byte,
        including its indentation, because the reply is spliced back at the
        offsets it came from."""
        client, stub = _client(stub_response(text="REPLACED"))

        result = quick_edit(SELECTION, INSTRUCTION, settings(), client=client)

        assert result.replacement == "REPLACED"
        assert len(stub.calls) == 1
        request = stub.calls[0]
        assert request["system"] == SYSTEM_PROMPT
        sent = request["messages"][0]["content"]
        assert SELECTION in sent
        assert INSTRUCTION in sent
        # No tools: there is nothing to call in a single turn, and a definition
        # the model cannot use is a cost on every request.
        assert "tools" not in request

    def test_the_system_prompt_forbids_the_three_things_it_has_to(self) -> None:
        """Asserted on the constant, not on a model's behaviour. A model asked
        to 'edit this LaTeX' returns a whole document unless told not to, and
        that document spliced into a chapter is a file the user has to undo."""
        assert "ONLY" in SYSTEM_PROMPT
        assert "fences" in SYSTEM_PROMPT
        assert r"\begin{document}" in SYSTEM_PROMPT
        assert "whitespace" in SYSTEM_PROMPT

    def test_the_path_is_sent_when_the_editor_supplies_one(self) -> None:
        client, stub = _client(stub_response(text="x"))

        quick_edit(SELECTION, INSTRUCTION, settings(), path="chapters/one.tex",
                   client=client)

        assert "chapters/one.tex" in stub.calls[0]["messages"][0]["content"]

    def test_max_tokens_is_capped_well_under_the_agents_per_call_ceiling(self) -> None:
        """An edit's output is bounded by its input, so this is not the agent's
        16k -- a one-line selection must not buy a 16k-token answer."""
        config = settings()
        client, stub = _client(stub_response(text="x"))

        quick_edit(SELECTION, INSTRUCTION, config, client=client)

        assert stub.calls[0]["max_tokens"] == MIN_MAX_TOKENS
        assert MIN_MAX_TOKENS < config.agent_max_tokens_per_call

    def test_the_optional_fields_follow_the_configured_model(self) -> None:
        """A quick edit has no picker, but `AGENT_MODEL` still moves.

        The default is Opus 5, which takes both fields. Pointed at Haiku 4.5 --
        a one-line change in a deployment's .env -- an unconditional `thinking`
        would 400 EVERY quick edit, so the gate has to be here too and not
        only in the graph's turn. Asserted on the built request: the stub
        accepts any shape, so nothing but the kwargs proves the field is gone.
        """
        client, stub = _client(stub_response(text="x"))
        quick_edit(SELECTION, INSTRUCTION, settings(), client=client)
        assert stub.calls[0]["thinking"] == {"type": "adaptive"}
        assert stub.calls[0]["output_config"] == {"effort": EFFORT}

        client, stub = _client(stub_response(text="x"))
        quick_edit(SELECTION, INSTRUCTION,
                   settings(AGENT_MODEL="claude-haiku-4-5"), client=client)
        assert "thinking" not in stub.calls[0]
        assert "output_config" not in stub.calls[0]

    def test_no_task_budget_is_ever_sent(self) -> None:
        """One turn has nothing to pace, on any model."""
        client, stub = _client(stub_response(text="x"))

        quick_edit(SELECTION, INSTRUCTION, settings(), client=client)

        assert "task_budget" not in stub.calls[0]["output_config"]
        assert "betas" not in stub.calls[0]

    def test_a_long_selection_buys_more_but_never_past_the_ceiling(self) -> None:
        config = settings()

        # 6000 bytes at 3 bytes per token, doubled, is 4000 -- past the floor.
        assert max_tokens_for("x" * 6000, config) == 4000
        assert max_tokens_for("x" * 10_000_000, config) == config.agent_max_tokens_per_call


class TestTheGuards:
    def test_an_oversized_selection_is_refused_before_anything_is_sent(self) -> None:
        """Refused rather than truncated: an edit to a passage whose end the
        model never saw would splice over the part it could not read."""
        config = settings(AGENT_MAX_READ_BYTES=64)
        client, stub = _client()

        with pytest.raises(SelectionTooLarge) as caught:
            quick_edit("x" * 65, INSTRUCTION, config, client=client)

        assert "64" in str(caught.value)
        assert stub.calls == []

    def test_a_selection_at_the_ceiling_is_allowed(self) -> None:
        config = settings(AGENT_MAX_READ_BYTES=64)
        client, _stub = _client(stub_response(text="ok"))

        assert quick_edit("x" * 64, INSTRUCTION, config, client=client).replacement == "ok"

    def test_the_ceiling_is_counted_in_bytes_not_characters(self) -> None:
        """A thesis is full of accented names; counting characters would let a
        selection past a byte ceiling it exceeds."""
        config = settings(AGENT_MAX_READ_BYTES=10)
        client, _stub = _client()

        with pytest.raises(SelectionTooLarge):
            quick_edit("é" * 6, INSTRUCTION, config, client=client)


class TestTheResponse:
    def test_a_refusal_reads_no_content_and_comes_back_readable(self) -> None:
        """The shape that would be an IndexError: HTTP 200, `stop_reason`
        "refusal", EMPTY content, and `stop_details` left None even so."""
        refusal = stub_response(stop_reason="refusal", output_tokens=3)
        assert refusal.content == []
        assert refusal.stop_details is None
        client, _stub = _client(refusal)

        result = quick_edit(SELECTION, INSTRUCTION, settings(), client=client)

        assert result.replacement is None
        assert result.refusal == REFUSED
        # Still billed: a refusal read the input it declined to act on.
        assert result.cost_microdollars > 0

    def test_a_truncated_reply_is_not_applied(self) -> None:
        """Half a sentence spliced into the file is worse than nothing."""
        client, _stub = _client(
            stub_response(text="The result was good, and the data w", stop_reason="max_tokens"))

        result = quick_edit(SELECTION, INSTRUCTION, settings(), client=client)

        assert result.replacement is None
        assert result.refusal == TRUNCATED

    def test_a_reply_with_no_text_block_is_not_a_crash(self) -> None:
        client, _stub = _client(stub_response(thinking=True))

        assert quick_edit(SELECTION, INSTRUCTION, settings(), client=client).refusal == EMPTY

    def test_the_text_is_found_past_a_thinking_block(self) -> None:
        """Opus 5 thinks by default, so the text is never content[0]."""
        client, _stub = _client(stub_response(text="REPLACED", thinking=True))

        assert quick_edit(
            SELECTION, INSTRUCTION, settings(), client=client).replacement == "REPLACED"

    def test_whitespace_in_the_reply_is_handed_back_untouched(self) -> None:
        """The replacement is spliced at the selection's own offsets, so a
        stripped leading newline silently joins two paragraphs."""
        client, _stub = _client(stub_response(text="\n    indented line\n"))

        result = quick_edit(SELECTION, INSTRUCTION, settings(), client=client)

        assert result.replacement == "\n    indented line\n"

    def test_a_markdown_fence_is_stripped(self) -> None:
        """Told not to, does it anyway, and ```latex in a .tex file is a
        compile error in the author's document."""
        client, _stub = _client(stub_response(text="```latex\n\\textbf{hi}\n```"))

        result = quick_edit(SELECTION, INSTRUCTION, settings(), client=client)

        assert result.replacement == "\\textbf{hi}"

    def test_backticks_inside_a_passage_are_left_alone(self) -> None:
        client, _stub = _client(stub_response(text="a ``quoted'' word and ``` three"))

        result = quick_edit(SELECTION, INSTRUCTION, settings(), client=client)

        assert result.replacement == "a ``quoted'' word and ``` three"

    def test_the_four_counters_and_the_price_come_back(self) -> None:
        """Priced from Settings, not hardcoded: 1000 input at $5/Mtok is 5000
        microdollars, 100 output at $25/Mtok is 2500."""
        client, _stub = _client(
            stub_response(text="x", input_tokens=1000, output_tokens=100))

        result = quick_edit(SELECTION, INSTRUCTION, settings(), client=client)

        assert result.input_tokens == 1000
        assert result.output_tokens == 100
        assert result.cost_microdollars == 7500

    def test_the_price_follows_the_configured_rates(self) -> None:
        client, _stub = _client(
            stub_response(text="x", input_tokens=1000, output_tokens=100))

        result = quick_edit(
            SELECTION, INSTRUCTION,
            settings(AGENT_INPUT_COST_PER_MTOK=10.0, AGENT_OUTPUT_COST_PER_MTOK=50.0),
            client=client,
        )

        assert result.cost_microdollars == 15_000


class TestTheDailyCapCountsIt:
    """The load-bearing one. A quick edit creates no `agent_tasks` row, so if
    `budget.py` summed only that table this spend would be invisible -- and a
    new, uncapped path to the model is precisely what §6.1 exists to stop."""

    def test_a_quick_edit_moves_the_number_the_budget_returns(self, fx) -> None:
        config, engine, uid, project_id = fx
        with Session(engine) as session:
            before = spent_microdollars(session, uid)
            session.add(AgentQuickEdit(
                user_id=uid, project_id=project_id, input_tokens=1000,
                output_tokens=100, cost_microdollars=7500))
            session.commit()

            assert before == 0
            assert spent_microdollars(session, uid) == 7500
            # And it narrows what the next run may start under, which is the
            # half that makes the cap bite rather than merely report.
            assert user_budget(session, uid, config).max_tokens < clamp(0, config).max_tokens

    def test_quick_edits_and_runs_spend_from_the_same_cap(self, fx) -> None:
        config, engine, uid, project_id = fx
        with Session(engine) as session:
            session.add(AgentTask(
                project_id=project_id, user_id=uid, prompt="p", mode="review",
                status=TASK_COMPLETED, max_iterations=25, max_compiles=20,
                max_tokens=2_000_000, cost_microdollars=4_000_000))
            session.add(AgentQuickEdit(
                user_id=uid, project_id=project_id, cost_microdollars=500_000))
            session.commit()

            assert spent_microdollars(session, uid) == 4_500_000
            # (5_000_000 - 4_500_000) // 25
            assert user_budget(session, uid, config).max_tokens == 20_000

    def test_a_quick_edit_can_exhaust_the_cap_on_its_own(self, fx) -> None:
        """No per-call ceiling bounds the total, same as a run: what bounds it
        is this sum."""
        config, engine, uid, project_id = fx
        with Session(engine) as session:
            session.add(AgentQuickEdit(
                user_id=uid, project_id=project_id, cost_microdollars=5_000_000))
            session.commit()

            assert user_budget(session, uid, config).remaining == 0

    def test_a_quick_edit_outside_the_window_does_not_count(self, fx) -> None:
        config, engine, uid, project_id = fx
        with Session(engine) as session:
            session.add(AgentQuickEdit(
                user_id=uid, project_id=project_id, cost_microdollars=5_000_000,
                created_at=utc_now() - timedelta(hours=25)))
            session.commit()

            assert spent_microdollars(session, uid) == 0

    def test_another_users_quick_edit_is_not_charged_here(self, fx) -> None:
        config, engine, uid, project_id = fx
        with Session(engine) as session:
            theirs = User(name="O", email="other-qe@example.com",
                          password_hash=hash_password("password123"))
            session.add(theirs)
            session.commit()
            session.refresh(theirs)
            session.add(AgentQuickEdit(
                user_id=theirs.id, project_id=project_id,
                cost_microdollars=5_000_000))
            session.commit()

            assert spent_microdollars(session, uid) == 0
