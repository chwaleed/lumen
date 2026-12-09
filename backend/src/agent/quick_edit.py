"""One model call that rewrites a selected passage. Deliberately not a run.

Rewriting a sentence must not start the graph. A run means plan -> act ->
observe with nine tools, a compile budget, a staged overlay and a human review,
and all of that is the right shape for "tighten chapter one" and the wrong
shape for "make this sentence active voice". So this module is the whole
feature: selection + instruction in, replacement text out, applied straight
into the editor where Monaco's own undo stack reverses it. No `AgentTask`, no
overlay row, no graph, no worker, nothing to poll.

The one thing it shares with a run is the money, and that is the part that
matters. `budget.py` caps a user's spend over a rolling 24h by summing what
their runs cost; a second path to the model that it could not see would be
uncounted spend at roughly $0.06 a call. So every call here returns its
counters and its price, the service writes an `agent_quick_edits` row, and
`budget.py` sums both sources.

No `anthropic` import. `graph/model.py` is this package's ONE door to the SDK
-- B18, asserted in both directions by `test_tools_roundtrip.py` -- so the
client, the pricing and the content reader all come from there.
"""
from __future__ import annotations

from dataclasses import dataclass

from src.agent.catalog import request_options, spec_for
from src.agent.graph.model import _first_text, build_client, cost_microdollars
from src.core.config import Settings

# Says "only the replacement" four different ways, and that is not padding. A
# model asked to "edit this LaTeX" helpfully returns a whole compilable
# document -- preamble, \begin{document}, the lot -- and that document spliced
# into the middle of a chapter is a broken file the user then has to undo. The
# whitespace rule is load-bearing for the same reason: the replacement is
# spliced at the exact offsets the selection came from, so a stripped leading
# newline silently joins two paragraphs.
SYSTEM_PROMPT = """\
You rewrite one selected passage of a LaTeX document, in place.

You are given the author's instruction and the selected passage. Return ONLY \
the replacement for that passage.

- No explanation, no preamble, no commentary, no apology, no markdown code \
fences. Your entire reply is the replacement text.
- Never the surrounding document. No \\documentclass, no \\usepackage, no \
\\begin{document} wrapper: the selection is a slice from the middle of a file \
and your reply is spliced back into exactly the offsets it came from.
- Preserve the selection's leading and trailing whitespace, its indentation and \
its line breaks. If the selection begins with a newline or two spaces, so does \
your reply.
- Preserve the author's macros, environments and conventions. Change what the \
instruction asks for and nothing else.
- If the instruction does not apply to the passage, return the passage \
unchanged rather than inventing something else to do.
"""

# What the editor is told when the call produced no usable replacement. Phrased
# for a human, because it is rendered next to the selection they just made.
REFUSED = (
    "The model declined to make this edit. Try rephrasing the instruction, or "
    "select a smaller passage."
)
TRUNCATED = (
    "The replacement came back incomplete, so it was not applied -- splicing "
    "half a sentence into the file would be worse than doing nothing. Try a "
    "smaller selection."
)
EMPTY = "The model returned no replacement text, so nothing was changed."

# Output is bounded by input: an edit returns one passage, not a document. Not
# `agent_max_tokens_per_call`'s 16k -- that is sized for a turn that may write
# a whole file, and leaving it here would mean a one-line selection could
# silently buy a 16k-token answer.
#
# Three bytes per token is deliberately pessimistic for LaTeX (backslashes and
# braces tokenise badly), and the estimate is DOUBLED because an instruction
# like "expand this into a paragraph" legitimately returns more than it was
# given. The floor is not about the answer at all: Opus 5 thinks by default and
# thinking comes out of the same `max_tokens`, so a tight cap on a short
# selection would be spent reasoning and truncate the reply.
BYTES_PER_TOKEN = 3
MIN_MAX_TOKENS = 2048

# Mechanical rewriting, not research. Low effort keeps the thinking (and the
# latency the user is watching) proportionate to one sentence; `agent_effort`
# is the ceiling for a run that reads a project, which this is not.
EFFORT = "low"


class SelectionTooLarge(ValueError):
    """The selection is over the configured byte ceiling.

    Refused rather than truncated, and refused BEFORE the request is sent. A
    truncated selection would be edited into a passage whose end the model
    never saw, and the splice would then overwrite the part it could not read.
    """


@dataclass(frozen=True)
class QuickEditResult:
    """What one call produced, already read once.

    Either `replacement` or `refusal` is set, never both and never neither.
    The counters are populated in every case, including a refusal: that is an
    HTTP 200 that billed for the input it read, and spend that is not recorded
    is spend the cap cannot see.
    """

    replacement: str | None
    refusal: str | None
    input_tokens: int
    cache_creation_tokens: int
    cache_read_tokens: int
    output_tokens: int
    cost_microdollars: int


def max_tokens_for(selection: str, settings: Settings) -> int:
    """The ceiling this selection's call runs under.

    Public because the service prices the call against the remaining budget
    before making it: the 429 has to be answered from the same number the
    request will carry, or the check is about a different call than the one
    that happens.
    """
    estimate = 2 * (len(selection.encode()) // BYTES_PER_TOKEN)
    return min(settings.agent_max_tokens_per_call, max(MIN_MAX_TOKENS, estimate))


def quick_edit(
    selection: str,
    instruction: str,
    settings: Settings,
    *,
    path: str | None = None,
    client=None,
) -> QuickEditResult:
    """Rewrite `selection` per `instruction`. One request, no retry.

    `client` is injected by the tests and built here otherwise, the same seam
    the graph uses -- `build_client` raises on a missing key by name, so a
    deployment without one fails with something a deployer can act on.

    `tools` is absent, and so is the compaction beta: there is nothing to call
    and nothing to compact in a single turn, and a tool definition the model
    cannot use is just a cost on every request.
    """
    if len(selection.encode()) > settings.agent_max_read_bytes:
        raise SelectionTooLarge(
            f"This selection is {len(selection.encode())} bytes, over the "
            f"{settings.agent_max_read_bytes}-byte limit for a single edit. "
            "Select a smaller passage, or use the agent for a whole file."
        )

    client = build_client(settings) if client is None else client
    response = client.messages.create(
        model=settings.agent_model,
        max_tokens=max_tokens_for(selection, settings),
        system=SYSTEM_PROMPT,
        # Gated off the catalog row like the graph's turn, even though there is
        # no picker here. A quick edit always runs on the CONFIGURED model, and
        # `AGENT_MODEL` is a setting a deployer can move: pointed at Haiku 4.5
        # an unconditional `thinking` would 400 every quick edit in the
        # deployment. No `budget_tokens` and no sampling parameters either --
        # each is a 400 across this whole model generation. No task budget: one
        # turn has nothing to pace.
        **request_options(spec_for(settings.agent_model, settings), effort=EFFORT),
        messages=[{"role": "user", "content": _user_turn(selection, instruction, path)}],
    )

    usage = response.usage
    counters = {
        "input_tokens": usage.input_tokens,
        "cache_creation_tokens": usage.cache_creation_input_tokens,
        "cache_read_tokens": usage.cache_read_input_tokens,
        "output_tokens": usage.output_tokens,
        "cost_microdollars": cost_microdollars(usage, settings),
    }

    # Branch on stop_reason, never on the truthiness of stop_details: the API
    # populates stop_details only on a refusal and may leave it null even then.
    # A refusal is an HTTP 200 whose content may be empty, so reading
    # `content[0]` here would be an IndexError instead of a message.
    if response.stop_reason == "refusal":
        return QuickEditResult(replacement=None, refusal=REFUSED, **counters)
    if response.stop_reason == "max_tokens":
        return QuickEditResult(replacement=None, refusal=TRUNCATED, **counters)

    # `_first_text` iterates rather than indexing, because a thinking block
    # comes first whenever the model thought -- which, on Opus 5, is by default.
    text = _first_text(response.content)
    if text is None:
        return QuickEditResult(replacement=None, refusal=EMPTY, **counters)
    return QuickEditResult(replacement=_unfence(text), refusal=None, **counters)


def _user_turn(selection: str, instruction: str, path: str | None) -> str:
    """The instruction, and the selection delimited so its edges are exact.

    Tagged rather than quoted, with NO padding newlines around the selection:
    everything between the markers is the passage byte for byte, so the model
    can see that it ends in a newline. Padding would make the trailing
    whitespace rule unanswerable -- the model could not tell our newline from
    the author's.

    `path` is included when the editor sends it, because `.tex`, `.bib` and
    `.cls` want different edits to the same-looking text.
    """
    where = f"File: {path}\n" if path else ""
    return (
        f"{where}Instruction: {instruction}\n\n"
        "The selected passage is exactly the text between the markers below, "
        "including any leading or trailing whitespace:\n"
        f"<selection>{selection}</selection>\n\n"
        "Reply with the replacement for that passage and nothing else."
    )


def _unfence(text: str) -> str:
    """Drop a markdown fence the model added despite being told not to.

    Belt to the prompt's braces, and cheap: a stray ```latex line spliced into
    a .tex file is a compile error in the author's document, which is a worse
    outcome than any amount of defensiveness here. Only fires when the WHOLE
    reply is one fenced block, so a passage that legitimately contains three
    backticks mid-paragraph is untouched.

    The original outer whitespace is not preserved in this branch, and cannot
    be: if the model fenced its answer, the whitespace around the fence was its
    invention rather than the author's.
    """
    lines = text.strip().splitlines()
    if len(lines) < 2 or not lines[0].startswith("```") or lines[-1].strip() != "```":
        return text
    return "\n".join(lines[1:-1])
