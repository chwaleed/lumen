"""The document's sectioning skeleton.

This is what makes a 300-page thesis tractable without a semantic index, and the
reason is arithmetic: ~200 headings at roughly ten tokens each is ~2,000 tokens,
so the whole navigable structure fits in context. Semantic search exists because
a corpus will not fit in context. An outline will.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from sqlmodel import Session

from src.agent.models import AgentTask
from src.agent.overlay import overlay_creates
from src.agent.tools.base import (
    ToolContext,
    ToolError,
    args_hash,
    record_step,
    result_bytes,
    result_hash,
)
from src.agent.tools.files import _list_files, file_content, resolve_entry
from src.core.config import Settings

SECTION_LEVELS = ("part", "chapter", "section", "subsection", "subsubsection")

# The command, optional star, then the opening brace. The title itself is matched
# brace-aware below rather than by regex, because \section{On \texttt{main.tex}}
# nests braces and a greedy or lazy regex gets one of the two cases wrong. The
# brace must follow the command name (bar whitespace and the star), so
# \sectionmark -- fancyhdr's running head, not a heading -- does not match.
#
# Public because `search.classify_line` needs this exact object. It used to
# compile its own copy from SECTION_LEVELS, which looked safe and was not:
# sharing the LEVELS does not share the PATTERN, so changing `\*?\s*\{` here
# left a search hit and an outline entry disagreeing about what a heading is,
# with no test spanning both.
HEADING = re.compile(r"\\(" + "|".join(SECTION_LEVELS) + r")\*?\s*\{")
_LABEL = re.compile(r"\\label\s*\{([^}]*)\}")

# How far below a heading a \label may sit and still belong to it. Two lines,
# because the convention is the line immediately below and a blank line between
# them is common; further than that and it is someone else's label.
_LABEL_LOOKAHEAD = 2

# Only what the toolchain typesets. A heading found in a note or a data file
# sends the agent to edit something the document never includes.
_SOURCE_SUFFIXES = (".tex", ".ltx")


@dataclass(frozen=True)
class Heading:
    line: int
    level: int
    title: str
    label: str | None


@dataclass(frozen=True)
class Outline:
    headings: list[tuple[str, int, int, str, str | None]]
    has_sectioning: bool


def _strip_comment(line: str) -> str:
    """Drop a trailing LaTeX comment, respecting an escaped percent.

    A commented-out heading is not in the document, and listing it sends the
    agent to a section that does not typeset. Splitting on the first `%` would
    instead truncate `\\section{100\\% coverage}` mid-title.
    """
    out: list[str] = []
    index = 0
    while index < len(line):
        char = line[index]
        if char == "\\" and index + 1 < len(line):
            out.append(line[index:index + 2])
            index += 2
            continue
        if char == "%":
            break
        out.append(char)
        index += 1
    return "".join(out)


def _balanced(text: str, open_at: int) -> tuple[str, int]:
    """The contents of the brace group starting at `open_at`, and the index after it."""
    depth = 0
    index = open_at
    while index < len(text):
        # Skip the escaped CHARACTER, not just the backslash: advancing by one
        # still counts the `{` in `\section{A \{ brace}`, so depth never returns
        # to zero and the title swallows the rest of the line.
        if text[index] == "\\":
            index += 2
            continue
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return text[open_at + 1:index], index + 1
        index += 1
    # Unbalanced source. Taking the rest of the line beats dropping the heading:
    # the agent still learns the section exists and where it starts.
    return text[open_at + 1:], len(text)


def parse_outline(text: str) -> list[Heading]:
    """Every sectioning command, in document order.

    Pure on purpose -- no session, no DB -- so the parser is testable against
    strings, which is most of its value.
    """
    clean = [_strip_comment(line) for line in text.split("\n")]
    found: list[Heading] = []

    for number, line in enumerate(clean, start=1):
        for match in HEADING.finditer(line):
            title, after = _balanced(line, match.end() - 1)
            label = _label_for(clean, number, line[after:])
            found.append(Heading(line=number, level=SECTION_LEVELS.index(match.group(1)),
                                 title=title, label=label))

    return found


def _label_for(clean: list[str], number: int, rest_of_line: str) -> str | None:
    """The `\\label` belonging to the heading on line `number`, if there is one.

    Conventionally it sits on the line BELOW the heading, so the search looks
    ahead -- but it stops at the next heading, or a section with no label of its
    own would claim the next section's and route the agent to the wrong place.
    """
    same_line = _LABEL.search(rest_of_line)
    if same_line is not None:
        return same_line.group(1)
    for lookahead in clean[number:number + _LABEL_LOOKAHEAD]:
        if HEADING.search(lookahead):
            return None
        nearby = _LABEL.search(lookahead)
        if nearby is not None:
            return nearby.group(1)
    return None


def _outline(session: Session, task: AgentTask, *, iteration: int = 0,
             settings: Settings | None = None) -> Outline:
    """The project's headings as (path, line, level, title, label).

    `has_sectioning=False` with an empty list means "this document has no
    sectioning", which is a different answer from "nothing matched" -- the agent
    falls back to flat search instead of concluding the topic is absent. An empty
    list with `has_sectioning=True` cannot happen and would be a bug.

    `settings` is accepted so every tool's private half has the same signature,
    and unused because the outline has no ceiling: the point of the tool is that
    the whole structure fits in context, so truncating it would defeat it.
    """
    creates = overlay_creates(session, task.id)
    rows: list[tuple[str, int, int, str, str | None]] = []

    for info in _list_files(session, task):
        if info.is_asset or not info.path.endswith(_SOURCE_SUFFIXES):
            continue
        if info.staged_create:
            text = creates.get(info.path, "")
        else:
            # Through `file_content`, so a heading the agent only staged is
            # visible -- otherwise it writes a section and cannot find it again.
            text = file_content(session, task, resolve_entry(session, task, info.path))[0]
        for heading in parse_outline(text):
            rows.append((info.path, heading.line, heading.level,
                         heading.title, heading.label))

    skeleton = Outline(headings=rows, has_sectioning=bool(rows))
    record_step(session, task, node="tool", iteration=iteration, tool_name="outline",
                tool_input={},
                tool_args_sha256=args_hash({}),
                # `outline` takes no arguments, so the args digest is the same
                # on every call and the RESULT digest is the only thing that
                # can tell a repeat from a re-read after an edit.
                result_sha256=result_hash(skeleton),
                # §1.1 needs the COST of retrieval, and a row count cannot be
                # turned back into tokens after the fact. Through the shared
                # helper, not len(repr(...)): a repr counts Python's own quoting
                # and tuple punctuation, which never reaches the model.
                tool_output={"headings": len(rows),
                             "result_bytes": result_bytes(skeleton)})
    return skeleton


def outline(ctx: ToolContext, *, settings: Settings | None = None) -> Outline:
    """The public tool. Same shape as `list_files`: see its docstring for the rule."""
    with ctx.session() as session:
        task = session.get(AgentTask, ctx.task_id)
        if task is None:
            raise ToolError("This agent task no longer exists.")
        result = _outline(session, task, iteration=ctx.iteration,
                          settings=settings or ctx.settings)
        session.commit()
        return result
