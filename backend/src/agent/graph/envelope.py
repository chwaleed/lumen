"""C17 -- how a tool result crosses into the model's context.

Three things, and only three: the result is MARKED as data, it is capped at
`agent_step_payload_max_bytes`, and control characters are stripped out of it.

This is not a security boundary and nothing here should be described as one. A
model that decides to follow instructions it finds in a tool result will do so
whatever we wrap it in; the envelope makes the channel legible, not safe. What
it buys is cheap and real: the model is told which bytes came from a file
rather than from the user, a 2 MB log cannot eat the context window, and an
escape sequence cannot reformat the transcript on its way through. The payload
itself is delivered verbatim -- censoring it would hide the attempt from the
very transcript a reviewer reads to find it.
"""
from __future__ import annotations

import re

from src.core.config import Settings

# Fixed strings with no interpolation, because a caller asserts `startswith`
# and `endswith` on them -- the tool name goes INSIDE, on its own line.
#
# What the markers mean is explained once in SYSTEM_PROMPT, which is cached,
# rather than repeated in every envelope: the explanation is ~40 tokens and a
# run wraps dozens of results, so inlining it would buy nothing and be paid
# for every turn.
UNTRUSTED_OPEN = "<untrusted_tool_result>\n"
UNTRUSTED_CLOSE = "\n</untrusted_tool_result>"

# C0 and C1 controls, plus DEL -- except \t (\x09) and \n (\x0a), which a
# LaTeX file is full of and which stripping would corrupt every result.
# \r goes with the rest: dropping it normalises CRLF to LF, which is what the
# editor stores anyway.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def wrap_tool_result(tool_name: str, payload: str, settings: Settings) -> str:
    """Mark, cap and clean one tool result for delivery to the model.

    The cap is over the BODY, so the envelope's own markers are not charged
    against a caller's budget -- the returned string is at most the ceiling
    plus the two markers.

    Truncation announces itself. Silent truncation is the failure mode
    `read_file` refuses an over-sized whole-file read in order to avoid: an
    agent reasoning confidently about a document whose end it cannot see, with
    nothing in the transcript telling it so. Here the read is already a
    partial one, so the cap cannot be refused -- it has to be declared.
    """
    header = f"tool: {tool_name}\n"
    body = _CONTROL.sub("", payload).encode("utf-8")
    budget = settings.agent_step_payload_max_bytes - len(header.encode("utf-8"))

    if len(body) > budget:
        # The notice names only the original size, never the kept size: a
        # notice whose length depends on the number of bytes it leaves room
        # for is circular, and the loop that resolves it is not worth having.
        notice = (
            f"\n[truncated: {len(body)} bytes in total, the rest is not shown. "
            f"Narrow the request -- a range, a scope or a search -- to see more.]"
        )
        keep = max(budget - len(notice.encode("utf-8")), 0)
        # errors="ignore" because the cut can land mid-codepoint; the
        # alternative is a UnicodeDecodeError on any file with an accent in it.
        text = body[:keep].decode("utf-8", errors="ignore") + notice
    else:
        text = body.decode("utf-8", errors="ignore")

    return UNTRUSTED_OPEN + header + text + UNTRUSTED_CLOSE
