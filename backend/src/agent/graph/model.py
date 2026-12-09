"""The one file in this project that talks to Anthropic.

One call per invocation and no retry loop: whether a failed call is worth
repeating depends on the run's remaining budget and its halt reasons, which are
the graph's business, not the wrapper's.

Everything priced or shaped comes from the `Settings` the caller hands in --
never from a module constant -- so a test can price a run or tighten a ceiling
without a process-wide patch. `get_settings` is lru_cached, so a patched
environment would never reach it.
"""
from __future__ import annotations

from dataclasses import dataclass

from anthropic import Anthropic

from src.agent.catalog import request_options, spec_for
from src.core.config import Settings

# Compaction is the only reason this goes through `client.beta.messages`: the
# edit and the beta flag must travel together or the server ignores the edit.
COMPACTION_BETA = "compact-2026-01-12"
CONTEXT_MANAGEMENT = {"edits": [{"type": "compact_20260112"}]}

# The task budget is advisory and travels BESIDE compaction, never instead of
# it: the two betas are independent, and sending only this one would turn
# server-side compaction off while every test that checks a budget kept
# passing.
TASK_BUDGET_BETA = "task-budgets-2026-03-13"

# The API's floor. Below it the request is a 400, so it is also the default
# here: a caller that does not derive a budget still sends a legal one rather
# than silently sending none.
TASK_BUDGET_MINIMUM = 20_000

# Opus 5 allows at most FOUR cache_control breakpoints per request, and each one
# looks back at most TWENTY content blocks for a previous entry. Marking every
# ~15 blocks leaves slack for a turn that appends a tool_use/tool_result pair
# without pushing the next lookback past 20 -- at 20 it would be exact, and one
# extra block would miss the cache with no error.
CACHE_BREAKPOINT_EVERY = 15
MAX_CACHE_BREAKPOINTS = 4


@dataclass(frozen=True)
class ModelResult:
    """One model turn, already read once so the graph does not re-read it.

    `content` is the WHOLE content list, unmodified: it goes back into the
    transcript verbatim, because compaction state rides in blocks this code
    does not recognise and a reconstructed subset loses it silently.
    """

    content: list
    stop_reason: str
    refused: bool
    text: str | None
    tool_calls: list[dict]
    input_tokens: int
    cache_creation_tokens: int  # from cache_creation_INPUT_tokens
    cache_read_tokens: int  # from cache_read_INPUT_tokens
    output_tokens: int
    cost_microdollars: int


def build_client(settings: Settings) -> Anthropic:
    """The one place the model key is read.

    Raises rather than letting the SDK do it, and names the variable: a key
    that is simply absent otherwise surfaces as an `AuthenticationError` three
    frames inside the SDK at the first model call, long after startup, with
    nothing in the message a deployer can act on. Importing this module without
    a key stays fine -- the check is here, not at import.
    """
    if settings.anthropic_api_key is None:
        raise RuntimeError(
            "ANTHROPIC_API_KEY is not set. The agent worker needs it; nothing "
            "else in this service does."
        )
    return Anthropic(api_key=settings.anthropic_api_key)


def cost_microdollars(usage, settings: Settings) -> int:
    """What this turn cost, in microdollars, at the prices in `settings`.

    `input_tokens` is the UNCACHED REMAINDER only, so the three input counters
    sum to the prompt rather than overlapping -- adding them double-counts
    nothing, but treating `input_tokens` as the total undercounts the prompt.

    Dollars-per-million-tokens times tokens is dollars-per-million, which is
    microdollars already; the division and multiplication cancel, so there is
    no scale factor here to get wrong.
    """
    per_input = settings.agent_input_cost_per_mtok
    return round(
        usage.input_tokens * per_input
        + usage.cache_creation_input_tokens
        * per_input
        * settings.agent_cache_write_multiplier
        + usage.cache_read_input_tokens
        * per_input
        * settings.agent_cache_read_multiplier
        + usage.output_tokens * settings.agent_output_cost_per_mtok
    )


def with_cache_breakpoints(messages: list, settings: Settings) -> list:
    """A copy of `messages` with cache_control markers placed for a hit.

    Copies rather than marking in place, and drops any marker it finds: the
    breakpoints move every turn, and four stale ones exhaust the per-request
    maximum so this turn's placement would silently do nothing.

    Placed from the END backwards, so the last marker is always on the final
    block and the next turn's lookback reaches it. Below Opus 5's 512-token
    minimum cacheable prefix a breakpoint caches nothing -- silently, with
    `cache_creation_input_tokens` at 0 and no error -- which is why the step is
    counted in blocks of real content rather than in messages.
    """
    turns = [{**message, "content": content_blocks(message)} for message in messages]
    blocks = [block for turn in turns for block in turn["content"]]
    marked: set[int] = set()
    for index in _breakpoint_indices(len(blocks)):
        target = _markable_at_or_before(blocks, index)
        # None means every block from here back is unmarkable, and two
        # breakpoints can also walk back onto the same block. Both are no-ops
        # rather than errors: a breakpoint that cannot be placed costs a cache
        # hit, and a duplicate marker would waste one of the four the request
        # is allowed.
        if target is not None and target not in marked:
            blocks[target]["cache_control"] = {"type": "ephemeral"}
            marked.add(target)
    return turns


# A thinking block REJECTS `cache_control` -- "messages.1.content.0.thinking
# .cache_control: Extra inputs are not permitted", a 400 that kills the run.
# Thinking leads an assistant turn, so a breakpoint landing on the first block
# of one hits it every time.
#
# This only became reachable when conversations started being replayed: before
# that every run began at its own prompt, so earlier assistant turns -- and
# their thinking -- were never in `messages` to be marked.
UNMARKABLE_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})


def _markable_at_or_before(blocks: list, index: int) -> int | None:
    """The nearest block at or before `index` that can carry a marker.

    Walks BACKWARDS rather than forwards: a breakpoint caches everything up to
    and including its block, so moving it earlier shortens the cached prefix
    but keeps it valid, while moving it later would cache content the next
    turn has not sent yet.
    """
    while index >= 0:
        block = blocks[index]
        # A block that is not a dict cannot carry a marker at all. Both halves
        # of a real transcript normalise to dicts above, so this is a guard
        # against a future block shape rather than a live path.
        if isinstance(block, dict) and block.get("type") not in UNMARKABLE_BLOCK_TYPES:
            return index
        index -= 1
    return None


def call_model(
    client,
    messages: list,
    tools: list,
    settings: Settings,
    system: str | None = None,
    task_budget: int | None = None,
) -> ModelResult:
    """One Messages call, read into a ModelResult.

    Every optional field is gated off `catalog.spec_for(settings.agent_model)`,
    because the three models we offer agree on NONE of them: Haiku 4.5 rejects
    `thinking` outright, neither Haiku nor Sonnet takes `output_config.effort`,
    and only Opus 5 takes a task budget. Sending any of them to a model that
    does not support it is a 400 on every call of the run -- the exact class of
    failure a stub cannot catch, because a stub accepts any shape, which is why
    `test_per_model_request.py` asserts on the BUILT REQUEST instead.

    `budget_tokens`, `temperature`, `top_p` and `top_k` are absent for every
    model, not gated: each is a 400 across the whole current generation.

    `task_budget` is the token countdown the model is told about and paces
    itself against -- advisory, unlike `max_tokens`, which is the enforced cap
    the model cannot see and therefore gets cut off by. On a model that accepts
    it, it defaults to the API minimum rather than to nothing: a caller that
    forgets to derive one should get a smaller budget, not a run that silently
    has no countdown at all. On a model that does not, the field AND its beta
    header are both left off -- half of that pair is still a rejected request.

    `remaining` is deliberately absent. It exists for callers who rewrite
    history between requests and so have to tell the server what has been
    spent; this code resends the full conversation under server-side
    compaction, where the server tracks the countdown itself, and a
    client-computed `remaining` on top of full history under-reports the budget
    and makes the model wrap up early.

    `system` carries its OWN cache breakpoint, and that is the most valuable
    one in the request: `tools` and `system` render ahead of every message, so
    a breakpoint on the last system block caches the tool definitions with it,
    and that prefix is identical on every call of every run. Without this
    parameter the system prompt was unreachable -- it existed as a frozen
    constant that nothing sent, so the frozen-prefix argument was being made
    about text the API never saw.
    """
    request_system = (
        [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        if system else None
    )
    spec = spec_for(settings.agent_model, settings)
    # Compaction always; the task budget's beta ONLY alongside the field it
    # enables. The two travel together in both directions -- the field without
    # the header is silently ignored, the header without the field is a 400 on
    # a model that has neither.
    betas = []
    if spec.supports_compaction:
        betas.append(COMPACTION_BETA)
    if spec.supports_task_budget:
        betas.append(TASK_BUDGET_BETA)
    response = client.beta.messages.create(
        model=settings.agent_model,
        max_tokens=settings.agent_max_tokens_per_call,
        betas=betas,
        messages=with_cache_breakpoints(messages, settings),
        tools=tools,
        **({"context_management": CONTEXT_MANAGEMENT}
           if spec.supports_compaction else {}),
        **request_options(
            spec,
            effort=settings.agent_effort,
            task_budget=TASK_BUDGET_MINIMUM if task_budget is None else task_budget,
        ),
        **({} if request_system is None else {"system": request_system}),
    )
    # Branch on stop_reason, never on the truthiness of stop_details: the API
    # populates stop_details only on a refusal and may leave it null even then.
    refused = response.stop_reason == "refusal"
    usage = response.usage
    return ModelResult(
        content=response.content,
        stop_reason=response.stop_reason,
        refused=refused,
        text=_first_text(response.content),
        tool_calls=[
            {"id": block.id, "name": block.name, "input": block.input}
            for block in response.content
            if getattr(block, "type", None) == "tool_use"
        ],
        input_tokens=usage.input_tokens,
        cache_creation_tokens=usage.cache_creation_input_tokens,
        cache_read_tokens=usage.cache_read_input_tokens,
        output_tokens=usage.output_tokens,
        cost_microdollars=cost_microdollars(usage, settings),
    )


def _first_text(content: list) -> str | None:
    """The first text block's text, or None when the turn carried none.

    Iterates instead of indexing `content[0]`: a refusal arrives as HTTP 200
    with empty or partial content, and thinking blocks come first whenever the
    model thought, so `content[0].text` is wrong in both of the shapes that
    matter.
    """
    for block in content:
        if getattr(block, "type", None) == "text":
            return block.text
    return None


def content_blocks(message: dict) -> list[dict]:
    """One message's content as a list of fresh, markerless blocks.

    Public because `conversation.py` persists turns through it rather than
    writing a second serialiser. The two have the same requirement -- every
    field the API sent, nothing renamed, no `cache_control` -- and a second
    implementation of it is the C5 failure mode waiting for somewhere new to
    happen.
    """
    content = message["content"]
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [_block(block) for block in content]


def _block(block):
    """A response block or request block as a dict we may safely mark.

    Assistant turns hold the SDK's own block models, which cannot take a
    `cache_control` key; `model_dump` turns one into the same JSON the SDK
    would have serialised, so nothing is dropped or renamed on the way back.
    """
    if isinstance(block, dict):
        return {key: value for key, value in block.items() if key != "cache_control"}
    dump = getattr(block, "model_dump", None)
    if dump is None:
        return block
    return {key: value for key, value in dump().items() if key != "cache_control"}


def _breakpoint_indices(total: int) -> list[int]:
    """Which block indices to mark, counting back from the last block."""
    indices = []
    index = total - 1
    while index >= 0 and len(indices) < MAX_CACHE_BREAKPOINTS:
        indices.append(index)
        index -= CACHE_BREAKPOINT_EVERY
    return sorted(indices)
