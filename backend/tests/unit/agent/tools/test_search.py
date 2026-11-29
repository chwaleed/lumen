"""B8. Regex across the project, ranked by where the match landed.

`search` is the fine half of two-stage retrieval: `outline()` puts a 300-page
thesis's structure in context cheaply, and a scoped `search` turns a question
into five hits instead of hundreds. Most of what these tests police is RESULT
SIZE rather than matching, because context is resent every iteration -- hits
that arrive on iteration 3 are still being paid for on iteration 25.
"""
import pytest
from sqlmodel import select

from src.agent.models import AgentStep, AgentTask
from src.agent.overlay import stage_edit
from src.agent.replacements import Replacement
from src.agent.tools.base import ToolError, result_bytes
from src.agent.tools.files import resolve_entry
from src.agent.tools.outline import parse_outline
from src.agent.tools.search import (
    LINE_CAP,
    WHERE_RANK,
    classify_line,
    search,
    section_range,
)

from .conftest import PATTERN


def _stage_into_main(ctx, old: str, new: str) -> None:
    """Stage one replacement on `main.tex` for this task only."""
    with ctx.session() as session:
        task = session.get(AgentTask, ctx.task_id)
        stage_edit(session, ctx.task_id,
                   resolve_entry(session, task, "main.tex"),
                   Replacement(old, new), ctx.settings)
        session.commit()


class TestRanking:
    def test_heading_and_label_outrank_prose(self, ranked_ctx) -> None:
        got = search(ranked_ctx, PATTERN)
        wheres = [hit.where for hit in got.hits]
        # Guard the fixture before asserting the ordering: if the pattern stops
        # matching every category, the assertions below fail for the wrong
        # reason instead of testing ranking.
        assert set(wheres) == {"heading", "label", "index", "first_para", "body"}
        # Asserted BY POSITION, not presence: an implementation that returns the
        # hits in file order contains every right value in the wrong order, and
        # that is the bug this test exists for.
        assert wheres.index("heading") < wheres.index("first_para")
        assert wheres.index("label") < wheres.index("body")
        assert wheres[0] in {"heading", "label"}

    def test_ranking_beats_document_order(self, ctx) -> None:
        """The companion the test above needs to mean anything.

        `RANKED` lists its five categories in rank order BY LINE, so sorting on
        (path, line) and sorting on rank produce the identical sequence there --
        verified: dropping `WHERE_RANK` from the sort key leaves every other
        test in this file green. Here the document order is the inverse of the
        rank order, so only a ranked implementation passes.
        """
        _stage_into_main(ctx, "Hello world",
                         "Prose about frobs.\n\\section{frobs}")
        wheres = [hit.where for hit in search(ctx, "frobs").hits]
        assert wheres == ["heading", "body"]

    def test_index_entries_rank_with_labels(self) -> None:
        # An index is an author-curated topic map already in the source, so it
        # is the same quality of signal as a label, not a weaker one.
        assert WHERE_RANK["index"] == WHERE_RANK["label"]

    def test_classify_is_pure_and_total(self) -> None:
        # Catches a classifier that needs a session, and one that returns None
        # for a line it has no opinion about -- `WHERE_RANK[None]` is a KeyError
        # in the middle of a sort.
        assert classify_line(r"\section{X}", False) == "heading"
        assert classify_line(r"\label{x}", False) == "label"
        assert classify_line(r"\index{x}", False) == "index"
        assert classify_line("prose", True) == "first_para"
        assert classify_line("prose", False) == "body"

    @pytest.mark.parametrize("line", [
        r"\section{X}", r"\chapter*{X}", r"\subsection {X}", r"\part{X}",
        r"\subsubsection{X}", r"prose then \section{X}",
    ])
    def test_a_heading_is_the_same_thing_to_both_tools(self, line: str) -> None:
        """The test that was missing when `classify_line` and `parse_outline`
        compiled the same pattern twice. Catches a divergence in either copy:
        sharing SECTION_LEVELS shares the levels, not the `\\*?\\s*\\{` around
        them, so changing one left a search hit classified `body` while the
        outline listed the same line as a section -- and the hit then sorted
        below prose about it, which is the opposite of the ranking's point."""
        assert classify_line(line, False) == "heading"
        assert len(parse_outline(line)) == 1

    @pytest.mark.parametrize("line", [r"\sectionmark{X}", r"\sectioning", "prose"])
    def test_and_a_non_heading_is_a_non_heading_to_both(self, line: str) -> None:
        # `\sectionmark` is fancyhdr's running head, not a heading. The brace
        # must follow the command name, and both tools have to agree it does not.
        assert classify_line(line, False) == "body"
        assert parse_outline(line) == []


class TestSectionRange:
    def test_a_section_ends_at_the_next_same_level_heading(self) -> None:
        headings = parse_outline("\\section{A}\nx\n\\section{B}\ny\n")
        assert section_range(headings, 1, 4) == (1, 2)

    def test_a_section_contains_its_subsections(self) -> None:
        headings = parse_outline("\\section{A}\n\\subsection{A1}\nx\n\\section{B}\n")
        # A owns A1. Catches the off-by-one-level bug: a range that stops at the
        # first heading of ANY level ends at 1, so scoping to a chapter silently
        # misses nearly all the text the user meant.
        assert section_range(headings, 1, 4) == (1, 3)

    def test_the_last_section_runs_to_the_end(self) -> None:
        headings = parse_outline("\\section{A}\nx\ny\n")
        # The real last line, not a sentinel: this range is also handed to
        # read_file as offset/limit, where a huge number is a nonsense limit.
        assert section_range(headings, 1, 3) == (1, 3)

    def test_a_line_with_no_heading_is_refused(self) -> None:
        # The model writes the scope, so it has to be told rather than handed an
        # empty result set it would read as "the topic is absent".
        headings = parse_outline("\\section{A}\nx\n")
        with pytest.raises(ToolError):
            section_range(headings, 2, 2)


class TestScoping:
    def test_scoped_search_collapses_a_wide_result_set(self, big_search_ctx) -> None:
        wide = search(big_search_ctx, "widget")
        narrow = search(big_search_ctx, "widget", scope=("chapters/three.tex", 1))
        # Exactly three, pinned by the fixture contract. Catches a section_range
        # that leaks past the section, and one that stops short of its end.
        assert len(narrow.hits) == 3
        # The reduction is the reason this tool exists on a large document:
        # context is resent every iteration, so hundreds of hits on iteration 3
        # are still being paid for on iteration 25.
        assert len(wide.hits) >= 20 and len(narrow.hits) < len(wide.hits) / 5
        assert all(hit.path == "chapters/three.tex" for hit in narrow.hits)

    def test_a_heading_scope_stops_at_the_next_section(self, ctx) -> None:
        """`big_search_ctx`'s scoped chapter is one whole-file section.

        So its span and the end of the file coincide, and a `search` that
        scopes to (heading line, EOF) and never calls `section_range` passes
        every other test here -- verified. This file has a second section after
        the first, so only the real span works.
        """
        _stage_into_main(ctx, "Hello world", "\n".join([
            r"\section{alpha}", "a widget here",
            r"\section{beta}", "a widget there",
        ]))
        assert len(search(ctx, "widget").hits) == 2
        got = search(ctx, "widget", scope=("main.tex", 1))
        assert [hit.line_number for hit in got.hits] == [2]

    def test_an_uncapped_search_reports_that_it_was_capped(self, big_search_ctx) -> None:
        got = search(big_search_ctx, "widget", max_results=5)
        assert len(got.hits) == 5
        # Catches a cap that truncates silently: the agent cannot tell a
        # complete answer from a clipped one, so it stops looking.
        assert got.capped is True

    def test_a_result_that_exactly_fills_the_cap_is_not_capped(
            self, big_search_ctx) -> None:
        # Asserted AT the boundary, because a cap well above the hit count
        # cannot tell `>` from `>=` -- verified: `len(hits) >= cap` leaves every
        # other test in this file green. Off by one here, the agent is told a
        # complete answer was clipped and narrows a search that was already done.
        total = len(search(big_search_ctx, "widget", max_results=1000).hits)
        assert total > 0
        exact = search(big_search_ctx, "widget", max_results=total)
        assert len(exact.hits) == total
        assert exact.capped is False

    def test_a_locate_style_line_range_scope_works_too(self, big_search_ctx) -> None:
        whole = [hit.line_number for hit in search(
            big_search_ctx, "widget", path_glob="chapters/three.tex").hits]
        assert len(whole) == 3 and whole == sorted(whole)
        got = search(big_search_ctx, "widget",
                     scope=("chapters/three.tex", (1, whole[1])))
        # Asserted as an exact list rather than `all(...)`: `all()` over an
        # empty list passes vacuously, so this has to fail both for an
        # implementation that ignores the range and for one that drops
        # everything. §4.2 needs this shape and outline()'s to reach the same
        # downstream path, which is what keeps the tool surface small.
        assert [(hit.path, hit.line_number) for hit in got.hits] == [
            ("chapters/three.tex", whole[0]),
            ("chapters/three.tex", whole[1]),
        ]

    def test_path_glob_filters_by_path(self, ctx) -> None:
        # `chapters/intro.tex` and `appendix/intro.tex` both match, so an
        # implementation that accepts path_glob and ignores it fails here. A
        # glob every candidate already satisfies would not catch it.
        assert {hit.path for hit in search(ctx, "intro").hits} == {
            "chapters/intro.tex", "appendix/intro.tex"}
        got = search(ctx, "intro", path_glob="chapters/*.tex")
        assert {hit.path for hit in got.hits} == {"chapters/intro.tex"}

    def test_finds_a_term_only_present_in_the_overlay(self, ctx, other_ctx) -> None:
        _stage_into_main(ctx, "Hello", "Xylophone")
        # Read through the overlay like read_file, or the agent stages a term
        # and then cannot find what it just wrote.
        got = search(ctx, "Xylophone")
        assert [(hit.path, hit.line_number) for hit in got.hits] == [("main.tex", 1)]
        # ...and only this task's overlay: another task on the same project
        # still sees the snapshot.
        assert search(other_ctx, "Xylophone").hits == []

    def test_a_long_line_is_truncated_in_the_hit(self, ctx) -> None:
        # The hit is for orienting, not for reading the file: an untruncated
        # minified bibliography line could be the whole context window.
        long_line = "needle " + "x" * 600
        _stage_into_main(ctx, "Hello world", long_line)
        got = search(ctx, "needle")
        # Non-empty first, so the length assertion cannot pass vacuously.
        assert len(got.hits) == 1
        assert len(got.hits[0].line) == LINE_CAP < len(long_line)

    def test_an_invalid_regex_is_a_tool_error_not_a_crash(self, ctx) -> None:
        # The model wrote the pattern, so it has to be able to react to it.
        with pytest.raises(ToolError, match="pattern"):
            search(ctx, "(unclosed")

    def test_the_step_row_records_the_size_of_what_was_returned(
            self, big_search_ctx) -> None:
        got = search(big_search_ctx, "widget", max_results=5)
        with big_search_ctx.session() as session:
            step = session.exec(
                select(AgentStep).where(AgentStep.tool_name == "search")).one()
        # A row count cannot be turned back into tokens after the fact, so
        # §1.1's cost/benefit rule is unmeasurable without the byte count --
        # and it must count the hits RETURNED, not the ones found and dropped.
        assert step.tool_output["result_bytes"] == result_bytes(got)
        # STRICTLY greater than the hit text, which is what this recorder used
        # to count on its own: a hit's path, line number and bucket are ~40
        # bytes of context each, so counting the text alone undercounted a
        # 200-hit search by ~8 KB -- in the opposite direction to the other
        # four recorders' error, which is why the sum meant nothing.
        assert step.tool_output["result_bytes"] > sum(
            len(hit.line.encode("utf-8")) for hit in got.hits)
        assert step.tool_output["capped"] is True
