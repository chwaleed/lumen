"""Regex across the project, ranked by where the match landed.

The fine half of two-stage retrieval. `outline()` is the coarse half and is
cheap because the whole structure fits in context; this is what turns one of its
headings into the five lines that actually answer the question.

Result size matters more here than search speed, and it drives the design:
context is resent every iteration. A flat search for "compile" across 300 pages
returns hundreds of hits, and hundreds of hits entering context on iteration 3
are still being paid for on iteration 25. Scoped to one section it returns five.
That is the whole reason `scope` exists.
"""
from __future__ import annotations

import fnmatch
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
from src.agent.tools.outline import HEADING, Heading, parse_outline
from src.core.config import Settings

# Long enough to orient, short enough that a minified bibliography line is not
# most of a context window. The hit is a pointer; read_file is for reading.
LINE_CAP = 200

# A label often beats a heading as a signal: it is a name the author chose for
# the idea rather than prose about it, which is closer to how someone describes
# their own work out loud. An \index entry ranks with it, because an index is an
# author-curated topic map already sitting in the source.
WHERE_RANK = {"heading": 0, "label": 1, "index": 1, "first_para": 2, "body": 3}

# How far below a heading prose still counts as the section's opening paragraph.
# Three lines, because a heading is conventionally followed by its \label and
# sometimes an \index entry before any prose starts.
_FIRST_PARA_SPAN = 3


@dataclass(frozen=True)
class Hit:
    path: str
    line_number: int
    line: str
    where: str


@dataclass(frozen=True)
class SearchResult:
    hits: list[Hit]
    capped: bool
    # How many files the scope actually selected. A `scope` naming a path that
    # does not exist returns no hits, and so does a scope that resolved
    # perfectly and found nothing -- without this they are the same answer, and
    # an empty result the agent cannot tell apart from a typo is exactly the
    # input §8's repeat detector counts four times before anything halts.
    #
    # The alternative was raising on an unmatched scope. Worse: a scope is
    # often a prefix the agent inferred from `outline`, and refusing the call
    # teaches it to stop narrowing -- which is the whole cost argument for
    # `scope` existing. Zero-with-a-scope-set is a message, not a failure.
    #
    # Files SELECTED, not files with hits: counting the latter would collapse
    # straight back into the empty result this distinguishes.
    scope_matched: int


def classify_line(line: str, is_first_para: bool) -> str:
    """Which `WHERE_RANK` bucket this line is. Pure, and total: always a key."""
    # The outline's own compiled regex, not a second copy of it: the two used
    # to be built from the same SECTION_LEVELS, which shares the levels and not
    # the pattern.
    if HEADING.search(line):
        return "heading"
    if "\\label" in line:
        return "label"
    if "\\index" in line:
        return "index"
    return "first_para" if is_first_para else "body"


def section_range(headings: list[Heading], line: int, total_lines: int) -> tuple[int, int]:
    """The line span the heading at `line` owns.

    Ends where the next heading of the same or HIGHER level begins, so a chapter
    contains its sections. A range that stopped at the first subsection would
    silently miss most of the text the user meant by "that chapter".

    Takes `total_lines` rather than returning a sentinel for the last section,
    because this range is also handed to `read_file` as `offset`/`limit`, where
    a sentinel is a nonsense limit.
    """
    chosen = next((h for h in headings if h.line == line), None)
    if chosen is None:
        raise ToolError(
            f"No heading begins at line {line}; scope must name one from outline()."
        )
    for heading in headings:
        if heading.line > chosen.line and heading.level <= chosen.level:
            return (chosen.line, heading.line - 1)
    return (chosen.line, total_lines)


def _search(
    session: Session,
    task: AgentTask,
    pattern: str,
    scope: tuple[str, int] | tuple[str, tuple[int, int]] | None = None,
    path_glob: str | None = None,
    max_results: int | None = None,
    *,
    iteration: int = 0,
    settings: Settings,
) -> SearchResult:
    cap = max_results or settings.agent_search_max_results

    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        # The model wrote this pattern, so it has to be able to read the refusal
        # and write another one.
        raise ToolError(f"Invalid search pattern: {exc}") from exc

    # Both shapes feed one downstream path: a (path, line) heading identifier
    # from outline() and a (path, (start, end)) range from locate(). §4.2 wants
    # both, and one code path is what keeps the tool surface small.
    scope_path: str | None = None
    scope_span: tuple[int, int] | None = None
    scope_heading: int | None = None
    if scope is not None:
        scope_path, second = scope
        if isinstance(second, tuple):
            scope_span = second
        else:
            scope_heading = second

    creates = overlay_creates(session, task.id)
    hits: list[Hit] = []
    selected = 0

    for info in _list_files(session, task):
        if info.is_asset:
            continue
        if path_glob and not fnmatch.fnmatch(info.path, path_glob):
            continue
        if scope_path is not None and info.path != scope_path:
            continue
        selected += 1

        if info.staged_create:
            text = creates.get(info.path, "")
        else:
            # Through `file_content`, so a term the agent itself just staged is
            # findable -- and another task's staging is not.
            text = file_content(
                session, task, resolve_entry(session, task, info.path))[0]
        lines = text.split("\n")

        headings = parse_outline(text)
        span = scope_span
        if scope_heading is not None:
            span = section_range(headings, scope_heading, len(lines))
        heading_lines = {h.line for h in headings}

        for number, line in enumerate(lines, start=1):
            if span is not None and not span[0] <= number <= span[1]:
                continue
            if not compiled.search(line):
                continue
            opened_at = max((h for h in heading_lines if h <= number), default=0)
            is_first_para = opened_at > 0 and number - opened_at <= _FIRST_PARA_SPAN
            hits.append(Hit(
                path=info.path,
                line_number=number,
                line=line[:LINE_CAP],
                where=classify_line(line, is_first_para),
            ))

    # Ranked by WHERE it matched before where it sits: with a cap in play, the
    # hits that survive should be the best signals, not the first file read.
    hits.sort(key=lambda hit: (WHERE_RANK[hit.where], hit.path, hit.line_number))
    capped = len(hits) > cap
    hits = hits[:cap]

    found = SearchResult(hits=hits, capped=capped, scope_matched=selected)
    args = {"pattern": pattern, "scope": list(scope) if scope else None,
            "path_glob": path_glob, "max_results": cap}
    record_step(
        session, task, node="tool", iteration=iteration, tool_name="search",
        tool_input=args,
        tool_args_sha256=args_hash(args),
        # The whole result, so re-running one search after an edit that moved
        # nothing it matched reads as the repeat it is.
        result_sha256=result_hash(found),
        # §1.1 needs the COST of retrieval, and a row count cannot be turned
        # back into tokens after the fact. Over the whole result and not the hit
        # text alone: a hit's path, line number and bucket are ~40 bytes of
        # context each, which undercounted a 200-hit search by ~8 KB.
        tool_output={"hits": len(hits), "capped": capped,
                     "scope_matched": selected,
                     "result_bytes": result_bytes(found)},
    )
    return found


def search(
    ctx: ToolContext,
    pattern: str,
    scope: tuple[str, int] | tuple[str, tuple[int, int]] | None = None,
    path_glob: str | None = None,
    max_results: int | None = None,
    *,
    settings: Settings | None = None,
) -> SearchResult:
    """The public tool. Same shape as `list_files`: see its docstring for the rule."""
    with ctx.session() as session:
        task = session.get(AgentTask, ctx.task_id)
        if task is None:
            raise ToolError("This agent task no longer exists.")
        result = _search(session, task, pattern, scope, path_glob, max_results,
                         iteration=ctx.iteration, settings=settings or ctx.settings)
        session.commit()
        return result
