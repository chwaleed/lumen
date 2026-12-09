"""The model's conversation, stored and replayed.

The whole design rests on one property: a content block survives
`model_validate -> model_dump -> JSON -> back` with every field it arrived
with, INCLUDING fields this code does not know about. Compaction state is one
of those, so a round trip that silently dropped an unrecognised block or field
would lose it with no error -- the C5 failure mode in a new place. The first
test here exists to make that break loudly if it ever stops being true.

Real SDK models, not `conftest`'s stubs, for exactly that reason: the claim
being pinned is about the SDK's `extra='allow'` base model, and a
`SimpleNamespace` whose `model_dump` returns its own kwargs would pass this
test while proving nothing.
"""
from __future__ import annotations

import pytest
from anthropic.types import TextBlock
from anthropic.types.beta import BetaCompactionBlock
from sqlmodel import Session, select

from src.agent.graph.conversation import (
    _replayable,
    append_messages,
    load_messages,
    prune_compacted,
)
from src.agent.graph import run_task
from src.agent.graph.plan import plan
from src.agent.models import AgentConversation, AgentMessage
from tests.unit.agent.graph.conftest import StubModel, stub_response, task_with


@pytest.fixture()
def conversation(graph_ctx) -> tuple[object, int]:
    """(session_factory, conversation_id) for an empty conversation."""
    ctx, engine, _ = graph_ctx
    with Session(engine) as session:
        row = AgentConversation(project_id=ctx.project_id, user_id=ctx.user_id)
        session.add(row)
        session.commit()
        session.refresh(row)
        return ctx.session, row.id


def test_an_unknown_block_field_survives_the_round_trip(conversation) -> None:
    """C5, at the storage boundary.

    The block is a REAL SDK model carrying a field the SDK has no attribute
    for. If `extra='allow'` ever changes, or if the store ever starts rebuilding
    a message from the blocks it recognises, this is the test that says so --
    and it says so here rather than as a conversation that mysteriously stops
    compacting fifty turns later.
    """
    session_factory, conversation_id = conversation
    block = TextBlock.model_validate(
        {"type": "text", "text": "hi", "mystery_state": {"k": [1, 2]}})

    with session_factory() as session:
        append_messages(session, conversation_id,
                        [{"role": "assistant", "content": [block]}])
        session.commit()
    with session_factory() as session:
        loaded = load_messages(session, conversation_id)

    assert loaded == [{"role": "assistant", "content": [
        {"type": "text", "text": "hi", "citations": None,
         "mystery_state": {"k": [1, 2]}},
    ]}]


def test_a_compaction_block_is_stored_whole(conversation) -> None:
    """The block the API requires back verbatim, including its signature.

    `encrypted_content` and `signature` are what the server reads to replace
    the compacted history; a store that kept only `content` would send back a
    summary the API cannot verify.
    """
    session_factory, conversation_id = conversation
    block = BetaCompactionBlock.model_validate({
        "type": "compaction", "content": "...so far", "signature": "sig",
        "encrypted_content": "enc",
    })

    with session_factory() as session:
        append_messages(session, conversation_id,
                        [{"role": "assistant", "content": [block]}])
        session.commit()
    with session_factory() as session:
        stored = load_messages(session, conversation_id)[0]["content"][0]

    assert stored["type"] == "compaction"
    assert stored["content"] == "...so far"
    assert stored["signature"] == "sig"
    assert stored["encrypted_content"] == "enc"


def test_turns_append_in_send_order(conversation) -> None:
    """`seq` continues from what is already stored, across calls.

    Restarting at zero would collide on the unique index and, worse, would make
    the replay order depend on the row id.
    """
    session_factory, conversation_id = conversation
    with session_factory() as session:
        append_messages(session, conversation_id, [{"role": "user", "content": "one"}])
        session.commit()
    with session_factory() as session:
        append_messages(session, conversation_id, [
            {"role": "assistant", "content": [TextBlock(type="text", text="two")]},
            {"role": "user", "content": "three"},
        ])
        session.commit()

    with session_factory() as session:
        rows = session.exec(
            select(AgentMessage)
            .where(AgentMessage.conversation_id == conversation_id)
            .order_by(AgentMessage.seq)
        ).all()

    assert [(row.seq, row.role) for row in rows] == [
        (0, "user"), (1, "assistant"), (2, "user")]


def test_a_string_turn_is_stored_as_a_text_block(conversation) -> None:
    """The seeded prompt arrives as a bare string; it comes back as blocks.

    Normalising on the way IN rather than on the way out, so everything read
    back from the store has one shape and the replay never has to branch.
    """
    session_factory, conversation_id = conversation
    with session_factory() as session:
        append_messages(session, conversation_id,
                        [{"role": "user", "content": "fix the citation"}])
        session.commit()
    with session_factory() as session:
        loaded = load_messages(session, conversation_id)

    assert loaded == [{"role": "user", "content": [
        {"type": "text", "text": "fix the citation"}]}]


def test_a_stale_cache_marker_is_not_stored(conversation) -> None:
    """`cache_control` is placed per request and must not be persisted.

    The breakpoints move every turn and only four are allowed per request, so
    stored markers would spend the budget on positions this turn did not
    choose -- a silent cache miss with `cache_creation_input_tokens` at 0.
    """
    session_factory, conversation_id = conversation
    with session_factory() as session:
        append_messages(session, conversation_id, [{"role": "user", "content": [
            {"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}},
        ]}])
        session.commit()
    with session_factory() as session:
        loaded = load_messages(session, conversation_id)

    assert loaded == [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]


def _plan_state(task_id: int, **overrides) -> dict:
    return {
        "task_id": task_id,
        "iteration": 0,
        "messages": [{"role": "user", "content": "Fix the error."}],
        "pending_tool_calls": [],
        "tool_results": [],
        "halt_reason": None,
        "summary": None,
        "stalls": 0,
        "nudge": None,
        **overrides,
    }


def _with_conversation(engine, project_id: int, user_id: int) -> int:
    with Session(engine) as session:
        row = AgentConversation(project_id=project_id, user_id=user_id)
        session.add(row)
        session.commit()
        session.refresh(row)
        task_with(session, conversation_id=row.id)
        return row.id


class TestPlanStoresTheTurn:
    def test_the_flush_and_the_answer_are_both_stored(self, graph_ctx) -> None:
        """Both halves of the exchange, in the order they were sent.

        The flushed `tool_result` turn is stored as well as the assistant turn,
        and that is not symmetry for its own sake: the next request is rebuilt
        from these rows, so a stored assistant turn whose results were not
        stored leaves a `tool_use` id unanswered -- a 400 on the first message
        of the next run, which no stub can catch.
        """
        ctx, engine, task_id = graph_ctx
        conversation_id = _with_conversation(engine, ctx.project_id, ctx.user_id)
        stub = StubModel([stub_response(text="done")])
        state = _plan_state(task_id, tool_results=[
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}])

        plan(state, ctx, stub, tools=[])

        with ctx.session() as session:
            stored = load_messages(session, conversation_id)
        assert [turn["role"] for turn in stored] == ["user", "assistant"]
        assert stored[0]["content"][0]["tool_use_id"] == "toolu_1"
        assert stored[1]["content"][0]["text"] == "done"

    def test_a_task_with_no_conversation_stores_nothing(self, graph_ctx) -> None:
        """Today's behaviour, unchanged, for every run that predates threading."""
        ctx, _engine, task_id = graph_ctx
        stub = StubModel([stub_response(text="done")])

        plan(_plan_state(task_id), ctx, stub, tools=[])

        with ctx.session() as session:
            assert session.exec(select(AgentMessage)).all() == []


class TestPruning:
    def test_rows_before_a_compaction_block_are_deleted(self, conversation) -> None:
        """What bounds storage: the compaction trigger, not the turn count."""
        session_factory, conversation_id = conversation
        with session_factory() as session:
            append_messages(session, conversation_id, [
                {"role": "user", "content": "one"},
                {"role": "assistant", "content": [{"type": "text", "text": "two"}]},
                {"role": "user", "content": "three"},
                {"role": "assistant", "content": [
                    {"type": "compaction", "content": "so far", "signature": "sig"},
                ]},
            ])
            session.commit()

        with session_factory() as session:
            deleted = prune_compacted(session, conversation_id)
            session.commit()
        with session_factory() as session:
            kept = load_messages(session, conversation_id)

        assert deleted == 3
        assert [turn["content"][0]["type"] for turn in kept] == ["compaction"]

    def test_a_compaction_block_with_null_content_prunes_nothing(
            self, conversation) -> None:
        """The summary was blocked or it failed, so nothing was summarised.

        `content` is nullable on the block and null is a real state the API
        returns. Treating it as a boundary anyway would delete turns that exist
        nowhere else -- history thrown away precisely when the mechanism meant
        to preserve it did not run.
        """
        session_factory, conversation_id = conversation
        with session_factory() as session:
            append_messages(session, conversation_id, [
                {"role": "user", "content": "one"},
                {"role": "assistant", "content": [
                    {"type": "compaction", "content": None, "signature": "sig"},
                ]},
            ])
            session.commit()

        with session_factory() as session:
            deleted = prune_compacted(session, conversation_id)
            session.commit()
        with session_factory() as session:
            kept = load_messages(session, conversation_id)

        assert deleted == 0
        assert len(kept) == 2

    def test_the_newest_compaction_block_is_the_boundary(self, conversation) -> None:
        """A long conversation compacts more than once.

        Pruning at the FIRST block would leave every turn between the two, and
        the API has already stopped reading them.
        """
        session_factory, conversation_id = conversation
        with session_factory() as session:
            append_messages(session, conversation_id, [
                {"role": "user", "content": "one"},
                {"role": "assistant", "content": [
                    {"type": "compaction", "content": "first", "signature": "a"}]},
                {"role": "user", "content": "two"},
                {"role": "assistant", "content": [
                    {"type": "compaction", "content": "second", "signature": "b"}]},
            ])
            session.commit()

        with session_factory() as session:
            prune_compacted(session, conversation_id)
            session.commit()
        with session_factory() as session:
            kept = load_messages(session, conversation_id)

        assert [turn["content"][0].get("content") for turn in kept] == ["second"]

    def test_plan_prunes_after_storing_a_compaction_block(self, graph_ctx) -> None:
        """The prune rides with the write, so storage is bounded without a sweep.

        Found by BLOCK TYPE, not by `stop_reason`: `pause_after_compaction` is
        unset, so the turn carrying the block still reports `end_turn` and a
        check on the stop reason would prune nothing, for ever, silently.
        """
        ctx, engine, task_id = graph_ctx
        conversation_id = _with_conversation(engine, ctx.project_id, ctx.user_id)
        with ctx.session() as session:
            append_messages(session, conversation_id,
                            [{"role": "user", "content": "ancient history"}])
            session.commit()

        compacting = stub_response(text="done")
        compacting.content.insert(0, type(compacting.content[0])(
            type="compaction", content="so far", signature="sig",
            model_dump=lambda: {"type": "compaction", "content": "so far",
                                "signature": "sig"}))

        plan(_plan_state(task_id), ctx, StubModel([compacting]), tools=[])

        with ctx.session() as session:
            kept = load_messages(session, conversation_id)
        assert [turn["role"] for turn in kept] == ["assistant"]
        assert kept[0]["content"][0]["type"] == "compaction"


class TestSeeding:
    """Asserted on the BUILT REQUEST, not on state.

    The claim is about what the API receives. A stub accepts any shape, so a
    state-level assertion passes against a seed that was assembled correctly
    and then never sent -- which is the class of miss this feature has already
    had four times.
    """

    PROMPT = "Fix the undefined control sequence."

    def test_a_threaded_run_sends_the_stored_conversation(self, graph_ctx) -> None:
        ctx, engine, task_id = graph_ctx
        conversation_id = _with_conversation(engine, ctx.project_id, ctx.user_id)
        with ctx.session() as session:
            append_messages(session, conversation_id, [
                {"role": "user", "content": "add a figure"},
                {"role": "assistant", "content": [
                    {"type": "text", "text": "added it"}]},
            ])
            session.commit()
        stub = StubModel([stub_response(text="done")])

        run_task(task_id, stub, ctx)

        sent = stub.calls[0]["messages"]
        assert [turn["role"] for turn in sent] == ["user", "assistant", "user"]
        assert sent[0]["content"][0]["text"] == "add a figure"
        assert sent[1]["content"][0]["text"] == "added it"
        assert sent[2]["content"][0]["text"] == self.PROMPT

    def test_a_task_with_no_conversation_sends_only_its_prompt(
            self, graph_ctx) -> None:
        """Today's behaviour, byte for byte, for every unthreaded run."""
        ctx, _engine, task_id = graph_ctx
        stub = StubModel([stub_response(text="done")])

        run_task(task_id, stub, ctx)

        # `cache_control` is placed by the request builder, so the block is
        # compared on the fields the seed is responsible for.
        sent = stub.calls[0]["messages"]
        assert len(sent) == 1
        assert sent[0]["role"] == "user"
        assert [block["type"] for block in sent[0]["content"]] == ["text"]
        assert sent[0]["content"][0]["text"] == self.PROMPT

    def test_the_new_user_turn_is_stored_for_the_next_run(self, graph_ctx) -> None:
        """Otherwise the thread forgets the message that started this run.

        `plan` stores the flush and the answer; the seeded prompt passes
        through neither, so if the seed does not store it the next run replays
        a conversation with the assistant's reply and no question.
        """
        ctx, engine, task_id = graph_ctx
        conversation_id = _with_conversation(engine, ctx.project_id, ctx.user_id)
        stub = StubModel([stub_response(text="done")])

        run_task(task_id, stub, ctx)

        with ctx.session() as session:
            stored = load_messages(session, conversation_id)
        assert [turn["role"] for turn in stored] == ["user", "assistant"]
        assert stored[0]["content"] == [{"type": "text", "text": self.PROMPT}]

    def test_a_recovered_run_does_not_ask_its_question_twice(
            self, graph_ctx) -> None:
        """`run_task` is re-entered for the same task after a crash.

        There is no checkpointer, so recovery restarts the run -- and the
        prompt it would seed is already the tail of the stored conversation
        from the attempt that died. Appending it again would charge the user
        for a duplicated question on every crash and grow the thread without
        bound.
        """
        ctx, engine, task_id = graph_ctx
        conversation_id = _with_conversation(engine, ctx.project_id, ctx.user_id)
        with ctx.session() as session:
            append_messages(session, conversation_id, [
                {"role": "user", "content": self.PROMPT},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "toolu_1", "name": "outline",
                     "input": {}}]},
            ])
            session.commit()
        stub = StubModel([stub_response(text="done")])

        run_task(task_id, stub, ctx)

        sent = stub.calls[0]["messages"]
        assert [turn["role"] for turn in sent] == ["user"]
        assert [block["text"] for block in sent[0]["content"]] == [self.PROMPT]


def test_a_dangling_tool_use_turn_is_not_replayed(conversation) -> None:
    """A run that died between the tool call and its result leaves one.

    `plan` stores the flushed `tool_result` turn together with the assistant
    turn that follows it, so the only message that can be left unanswered is
    the LAST one. Replaying it is a guaranteed 400 -- the API rejects a
    follow-up where a `tool_use` id has no matching `tool_result` -- which no
    stub can catch, so it is dropped on load instead.
    """
    session_factory, conversation_id = conversation
    with session_factory() as session:
        append_messages(session, conversation_id, [
            {"role": "user", "content": "fix it"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_1", "name": "read_file",
                 "input": {"path": "main.tex"}},
            ]},
        ])
        session.commit()
    with session_factory() as session:
        loaded = load_messages(session, conversation_id)

    assert [turn["role"] for turn in loaded] == ["user"]


class TestAnOrphanedToolUseAnywhereIsRemoved:
    """The 400 that killed live conversations 13 and 14.

    A crashed run leaves an assistant turn whose `tool_use` was never
    answered. That turn is LAST only until the user sends another message --
    then it is stranded mid-conversation, and every later request fails with
    "`tool_use` ids were found without `tool_result` blocks immediately
    after". The real transcripts carried one at messages 7 and 25.
    """

    def _ids(self, messages):
        return [
            block["id"]
            for message in messages
            for block in (message.get("content") or ())
            if isinstance(block, dict) and block.get("type") == "tool_use"
        ]

    def test_an_orphan_in_the_middle_goes(self) -> None:
        messages = [
            {"role": "user", "content": "fix it"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "Looking."},
                {"type": "tool_use", "id": "orphan", "name": "read_file", "input": {}},
            ]},
            # The next message is the user's FOLLOW-UP, not the results --
            # which is exactly how the orphan stops being last.
            {"role": "user", "content": "actually, do this instead"},
        ]

        kept = _replayable(messages)

        assert "orphan" not in self._ids(kept)
        # The prose beside the call survives: dropping the whole turn would
        # throw away what the model actually said.
        assert kept[1]["content"] == [{"type": "text", "text": "Looking."}]

    def test_an_answered_call_is_left_alone(self) -> None:
        # Without this, "remove every tool_use" would pass the test above.
        messages = [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "answered", "name": "read_file", "input": {}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "answered", "content": "ok"},
            ]},
        ]

        assert self._ids(_replayable(messages)) == ["answered"]

    def test_a_turn_of_nothing_but_an_orphan_is_dropped(self) -> None:
        # Stripping its only block would leave an empty assistant turn, which
        # the API will not take either.
        messages = [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "orphan", "name": "read_file", "input": {}},
            ]},
            {"role": "user", "content": "never mind"},
        ]

        kept = _replayable(messages)

        assert [m["role"] for m in kept] == ["user", "user"]
