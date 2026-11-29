"""B6. The document's sectioning skeleton, and the answer that is not "no match".

`has_sectioning` is why this module exists: "this document has no headings" and
"nothing matched your query" are different answers, and collapsing them makes an
agent stop looking instead of falling back to flat search.
"""
import dataclasses

import pytest
from sqlmodel import Session, select

from src.agent.models import AgentStep, AgentTask
from src.agent.overlay import stage_create, stage_edit
from src.agent.replacements import Replacement
from src.agent.tools.base import ToolError, result_bytes
from src.agent.tools.files import resolve_entry
from src.agent.tools.outline import Heading, outline, parse_outline
from src.file_entries.models import FileEntry
from src.file_snapshots.service import create_file_snapshot

DOC = r"""
\documentclass{report}
\begin{document}
\part{Front Matter}
\chapter{Introduction}
\label{ch:intro}
\section{Background}
Some prose about compile latency.
\subsection*{A starred one}
\subsubsection{Deep}\label{sss:deep}
\end{document}
"""


class TestParseOutline:
    def test_finds_every_level_in_document_order(self) -> None:
        # Catches a parser that misses a level, and one that groups by level
        # instead of keeping document order -- an outline out of order is not a
        # table of contents, it is a histogram.
        assert [(h.level, h.title) for h in parse_outline(DOC)] == [
            (0, "Front Matter"), (1, "Introduction"), (2, "Background"),
            (3, "A starred one"), (4, "Deep"),
        ]

    def test_attaches_a_label_that_follows_on_a_later_line(self) -> None:
        # Catches a parser that only looks on the heading's own line, which is
        # the common case in LaTeX source and would find no labels at all.
        by_title = {h.title: h for h in parse_outline(DOC)}
        assert by_title["Introduction"].label == "ch:intro"

    def test_attaches_a_label_on_the_same_line(self) -> None:
        # Catches a parser that only looks ahead.
        by_title = {h.title: h for h in parse_outline(DOC)}
        assert by_title["Deep"].label == "sss:deep"

    def test_label_is_none_when_absent(self) -> None:
        # Catches a parser that scans forward until it finds any label.
        by_title = {h.title: h for h in parse_outline(DOC)}
        assert by_title["Background"].label is None

    def test_a_label_belonging_to_the_next_heading_does_not_attach(self) -> None:
        # Catches an unbounded look-ahead: `First` would claim `sec:second` and
        # send the agent to the wrong section.
        got = parse_outline("\\section{First}\n\\section{Second}\n\\label{sec:second}\n")
        assert [(h.title, h.label) for h in got] == [
            ("First", None), ("Second", "sec:second"),
        ]

    def test_includes_starred_forms(self) -> None:
        # Unnumbered, but it typesets and the agent must be able to find it.
        assert any(h.title == "A starred one" for h in parse_outline(DOC))

    def test_line_numbers_are_one_based_and_point_at_the_command(self) -> None:
        # Catches an off-by-one: every other position the agent is shown is
        # 1-based, so a 0-based line here would be the only one that lies.
        lines = DOC.split("\n")
        for h in parse_outline(DOC):
            assert h.title in lines[h.line - 1]

    def test_ignores_a_commented_out_heading(self) -> None:
        # A commented heading is not in the document, and an outline that lists
        # it sends the agent to a section that does not typeset.
        assert parse_outline("% \\section{Ghost}\n\\section{Real}\n") == [
            Heading(line=2, level=2, title="Real", label=None)
        ]

    def test_ignores_a_heading_after_a_comment_on_the_same_line(self) -> None:
        # Catches the cheap version of the test above -- a parser that only
        # skips lines whose first character is `%`.
        assert parse_outline("Prose. % \\section{Ghost}\n") == []

    def test_keeps_a_title_holding_an_escaped_percent(self) -> None:
        # 100\% is prose, not a comment. `line.split("%")[0]` truncates the
        # title here and the heading is reported with half a name.
        assert [h.title for h in parse_outline(r"\section{100\% coverage}")] == [
            r"100\% coverage"
        ]

    def test_handles_braces_inside_a_title(self) -> None:
        # Catches a lazy regex: `\{([^}]*)\}` stops at the inner `}` and
        # reports `On \texttt{main.tex`.
        got = parse_outline(r"\section{On \texttt{main.tex} and friends}")
        assert got[0].title == r"On \texttt{main.tex} and friends"

    def test_a_title_does_not_swallow_the_rest_of_the_line(self) -> None:
        # The other half of the pair above: a greedy regex gets the nested case
        # right and this one wrong, which is why matching is brace-aware.
        got = parse_outline(r"\section{Short} and then \emph{more text}")
        assert got[0].title == "Short"

    def test_an_escaped_brace_in_a_title_does_not_swallow_the_line(self) -> None:
        # Skipping only the backslash still counts the escaped `{`, so depth
        # never returns to zero and the title runs past its closing brace.
        got = parse_outline(r"\section{A \{ brace} tail")
        assert got[0].title == r"A \{ brace"

    def test_ignores_a_command_that_merely_starts_with_a_level_name(self) -> None:
        # \sectionmark is fancyhdr's running head, not a heading. Catches a
        # pattern that allows anything between the command and its brace.
        assert parse_outline("\\sectionmark{Short title}\n") == []

    def test_an_unsectioned_document_parses_to_nothing(self) -> None:
        assert parse_outline("Just prose.\nMore prose.\n") == []


class TestOutlineTool:
    def test_reports_no_sectioning_rather_than_no_match(self, flat_ctx) -> None:
        got = outline(flat_ctx)

        assert got.headings == []
        # The distinction B6 exists for: an agent that reads emptiness as
        # "not found" stops looking instead of falling back to flat search.
        assert got.has_sectioning is False

    def test_spans_several_files_with_project_relative_paths(self, ctx, fixture) -> None:
        settings, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            task = session.get(AgentTask, task_id)
            create_file_snapshot(session, entry_id, "\\chapter{Top}\n")
            intro = resolve_entry(session, task, "chapters/intro.tex")
            create_file_snapshot(session, intro.id,
                                 "\\section{Intro}\n\\label{sec:intro}\n")
            session.commit()

        got = outline(ctx)

        assert got.has_sectioning is True
        # The whole tuple, so the shape is pinned: a basename here would make
        # chapters/intro.tex and appendix/intro.tex the same file, and reading
        # only the root file would miss every chapter of a real thesis.
        assert ("main.tex", 1, 1, "Top", None) in got.headings
        assert ("chapters/intro.tex", 1, 2, "Intro", "sec:intro") in got.headings

    def test_sees_a_heading_only_staged_in_the_overlay(self, ctx, fixture) -> None:
        # Catches reading snapshots directly instead of through `file_content`:
        # the agent would add a section, read the outline back, and not find it.
        settings, engine, _, entry_id, task_id = fixture
        with Session(engine) as session:
            entry = session.get(FileEntry, entry_id)
            stage_edit(session, task_id, entry,
                       Replacement("Hello world", "\\section{Staged}\nHello world"),
                       settings)
            session.commit()

        assert "Staged" in [h[3] for h in outline(ctx).headings]

    def test_sees_a_heading_in_a_staged_create(self, ctx, fixture) -> None:
        # A create has no FileEntry, so an implementation that resolves every
        # listed path raises instead of returning an outline at all.
        settings, engine, project_id, _, task_id = fixture
        with Session(engine) as session:
            stage_create(session, task_id, project_id, "chapters/new.tex",
                         "\\section{Brand new}\n", settings)
            session.commit()

        assert ("chapters/new.tex", 1, 2, "Brand new", None) in outline(ctx).headings

    def test_skips_files_the_toolchain_does_not_typeset(self, ctx, fixture, _nest) -> None:
        # Catches dropping the extension filter: a heading in a note file sends
        # the agent to edit something the document never includes.
        _, engine, project_id, _, _ = fixture
        with Session(engine) as session:
            _nest(session, project_id, "chapters", "notes.md",
                  "\\section{Not typeset}\n")

        assert "Not typeset" not in [h[3] for h in outline(ctx).headings]

    def test_records_the_call_with_the_bytes_it_returned(self, ctx, fixture) -> None:
        _, engine, _, entry_id, _ = fixture
        with Session(engine) as session:
            create_file_snapshot(session, entry_id, "\\section{Top}\n")
            session.commit()

        got = outline(ctx)

        with Session(engine) as session:
            step = session.exec(
                select(AgentStep).where(AgentStep.tool_name == "outline")
            ).one()
        assert step.node == "tool"
        assert set(step.tool_output) == {"headings", "result_bytes"}
        assert step.tool_output["headings"] == len(got.headings) == 1
        # Bytes, not rows: a row count cannot be turned back into tokens after
        # the fact, so §1.1's cost/benefit rule is unmeasurable without this.
        # Through the shared helper, because all five recorders are summed:
        # this used to be len(repr(rows)), which charges for Python's quoting
        # and tuple punctuation and so overcounted while `search` undercounted.
        assert step.tool_output["result_bytes"] == result_bytes(got)
        assert step.tool_output["result_bytes"] >= len(b"main.tex") + len(b"Top")

    def test_refuses_when_the_task_is_gone(self, ctx) -> None:
        with pytest.raises(ToolError):
            outline(dataclasses.replace(ctx, task_id=ctx.task_id + 1000))
