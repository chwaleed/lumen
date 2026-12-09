"""The MODEL's conversation: stored verbatim, replayed verbatim, pruned once
the API has stopped reading the early turns.

This is the file that makes compaction survive a run. The API writes the
summary itself and returns it as a CONTENT BLOCK the caller must store and
resend; nothing stored it, so the state died with the process and `run_task`
reseeded from the prompt every time.

Three rules, each of which is silent when broken:

1. VERBATIM. Turns go through `model.content_blocks` -- the same serialiser the
   request builder uses -- and never through a rebuild from the blocks this
   code recognises. Compaction state rides in fields and block types the SDK
   may not know, and `extra='allow'` is what carries them; `test_conversation`
   pins that round trip.

2. REPLAYABLE. A crashed run can leave an assistant turn whose `tool_use` ids
   were never answered, because the results and the turn that carries them are
   written together. Resending that is a 400 no stub can catch, so `load` drops
   it. Two user turns in a row are fine -- the API combines consecutive
   same-role messages.

3. PRUNABLE. The API ignores every block before a compaction block, so once one
   is stored the earlier rows are dead weight and are deleted. That, and not
   conversation length, is what bounds storage. A compaction block whose
   `content` is NULL is the exception: the summary was blocked or failed, the
   history it would have replaced is still live, and deleting it would discard
   turns nothing ever summarised.
"""
from __future__ import annotations

from sqlalchemy import delete, func
from sqlmodel import Session, select

from src.agent.graph.model import content_blocks
from src.agent.models import AgentMessage

# The block the API returns when it compacts. Found by TYPE and never by
# `stop_reason`: with `pause_after_compaction` unset -- our case -- the turn
# that carries a compaction block still reports `end_turn`, so a check on the
# stop reason finds nothing, prunes nothing, and grows for ever without error.
COMPACTION_BLOCK = "compaction"


def append_messages(
    session: Session, conversation_id: int, messages: list[dict]
) -> None:
    """Store `messages` at the end of the conversation, in send order.

    Does NOT commit: the caller owns the transaction, so a turn that is
    recorded and a turn that is stored land together or not at all.

    `seq` continues from what is already there rather than restarting at zero,
    which the unique index would reject anyway -- but the reason to compute it
    is the replay, which is ordered by `seq` and would otherwise depend on the
    row id for anything written in a second call.
    """
    highest = session.exec(
        select(func.max(AgentMessage.seq)).where(
            AgentMessage.conversation_id == conversation_id)
    ).one()
    next_seq = 0 if highest is None else highest + 1
    for offset, message in enumerate(messages):
        session.add(AgentMessage(
            conversation_id=conversation_id,
            seq=next_seq + offset,
            role=message["role"],
            content=content_blocks(message),
        ))


def load_messages(session: Session, conversation_id: int) -> list[dict]:
    """The stored conversation, ready to send.

    In `seq` order, with a trailing unanswered assistant turn dropped -- see
    rule 2 in the module docstring.
    """
    rows = session.exec(
        select(AgentMessage)
        .where(AgentMessage.conversation_id == conversation_id)
        .order_by(AgentMessage.seq)
    ).all()
    messages = [{"role": row.role, "content": row.content} for row in rows]
    return _replayable(messages)


def prune_compacted(session: Session, conversation_id: int) -> int:
    """Delete every row before the newest usable compaction block. Returns the
    number of rows deleted.

    Does NOT commit, for the same reason `append_messages` does not.

    The NEWEST one, because a long conversation compacts more than once and
    only the last block's history is still being read. Nothing earlier than the
    block's own message is touched within that message -- the blocks preceding
    a compaction block in the same turn are ignored by the API but the turn has
    to be resent whole, so pruning is per ROW and never per block.
    """
    rows = session.exec(
        select(AgentMessage)
        .where(AgentMessage.conversation_id == conversation_id)
        .order_by(AgentMessage.seq)
    ).all()
    boundary = None
    for row in rows:
        if _summarised_compaction(row.content):
            boundary = row.seq
    if boundary is None or boundary == 0:
        return 0
    return session.exec(
        delete(AgentMessage).where(
            AgentMessage.conversation_id == conversation_id,
            AgentMessage.seq < boundary,
        )
    ).rowcount


def _summarised_compaction(content: list) -> bool:
    """Whether this turn carries a compaction block that actually summarised.

    `content` being NULL on the block is a REAL state -- the summary was
    blocked or it failed -- and it means the earlier turns were never
    summarised at all. Treating it as a boundary would delete history that
    exists nowhere else, so it is deliberately not one.
    """
    return any(
        isinstance(block, dict)
        and block.get("type") == COMPACTION_BLOCK
        and block.get("content") is not None
        for block in content or ()
    )


def _replayable(messages: list[dict]) -> list[dict]:
    """`messages` with every unanswered `tool_use` block removed.

    EVERY turn, not just the last. The earlier version checked only the tail,
    reasoning that `plan` writes the flushed `tool_result` turn and the
    assistant turn together so a crash can only orphan the final one. That is
    true at the moment of the crash -- and stops being true the instant the
    user sends another message, which appends a turn AFTER the orphan and
    leaves it stranded mid-conversation for ever. Live conversations 13 and 14
    each carried one (at messages 7 and 25), and every later request 400'd with
    "`tool_use` ids were found without `tool_result` blocks immediately after".

    The blocks go, not the turn: an assistant turn usually carries text beside
    its calls, and dropping the lot would throw away what the model said. A
    turn left with no content at all is dropped, because an empty one is not a
    message the API will take.
    """
    kept: list[dict] = []
    for index, message in enumerate(messages):
        content = message.get("content") or ()
        if message.get("role") != "assistant" or not isinstance(content, list):
            kept.append(message)
            continue

        following = messages[index + 1] if index + 1 < len(messages) else None
        answered = {
            block.get("tool_use_id")
            for block in (following or {}).get("content") or ()
            if isinstance(block, dict) and block.get("type") == "tool_result"
        }
        surviving = [
            block
            for block in content
            if not (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("id") not in answered
            )
        ]
        if len(surviving) == len(content):
            kept.append(message)
        elif surviving:
            kept.append({**message, "content": surviving})
        # else: nothing left to say, so the turn goes entirely.
    return kept
