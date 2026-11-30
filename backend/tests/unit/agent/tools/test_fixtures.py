"""The fixture contract itself, asserted.

Eight Phase 2 tasks are written against `conftest.py`, several of them in
parallel, and some of their assertions depend on exact counts -- B17 asserts a
byte reduction, B8 asserts exactly three in-section hits. A fixture that drifts
would fail those tasks' tests for a reason that is not those tasks' fault, and
the implementer would debug their own correct code.

So the numbers the fixtures promise are pinned here. These tests exist to fail
loudly when a fixture changes, not to exercise any tool.
"""
from sqlmodel import Session, select

from src.agent.models import AgentTask
from src.agent.overlay import entry_path
from src.agent.tools.files import file_content
from src.file_entries.models import FileEntry

from .conftest import PATTERN, RANKED


def _read(ctx, path: str) -> str:
    """Read by project-relative path using only what exists before Task 3.

    Deliberately not `resolve_entry`: that is Task 3's, and a fixture-contract
    test that imports from the task it is meant to protect cannot run until that
    task lands -- which is exactly when the contract most needs checking.
    """
    with ctx.session() as session:
        task = session.get(AgentTask, ctx.task_id)
        for entry in session.exec(
            select(FileEntry).where(
                FileEntry.project_id == ctx.project_id,
                FileEntry.type == "file",
            )
        ).all():
            if entry_path(session, entry) == path:
                return file_content(session, task, entry)[0]
        raise AssertionError(f"fixture has no file at {path!r}")


class TestRanked:
    def test_every_line_the_ranking_test_needs_contains_the_pattern(self) -> None:
        matching = [line for line in RANKED.split("\n") if PATTERN in line]
        # Five categories: heading, label, index, first paragraph, body. If the
        # pattern stops matching one of them, Task 5's ordering assertion
        # asserts over hits that were never produced and raises instead.
        assert len(matching) == 5

    def test_the_fixture_serves_that_content(self, ranked_ctx) -> None:
        assert _read(ranked_ctx, "main.tex") == RANKED

    def test_ranked_alone_cannot_prove_a_ranking(self) -> None:
        """RANKED lists its categories in rank order BY LINE. That is the trap.

        Document order and rank order coincide, so sorting by `(path, line)` and
        by `(rank, path, line)` produce the same list -- deleting the rank key
        entirely leaves a ranking test green. Task 5 found this by mutation after
        the contract test above had already "verified" the fixture: presence of
        all five categories is necessary and nowhere near sufficient.

        Pinned here so the next ranking test is not built on this fixture alone.
        A real ranking assertion needs content whose document order is the
        INVERSE of rank order, which is what Task 5's companion test stages.
        """
        rank = {"heading": 0, "label": 1, "index": 1, "first_para": 2, "body": 3}
        hits = []
        for number, line in enumerate(RANKED.split("\n"), start=1):
            if PATTERN not in line:
                continue
            where = ("heading" if "\\section" in line
                     else "label" if "\\label" in line
                     else "index" if "\\index" in line
                     else "first_para" if number <= 4 else "body")
            hits.append((number, where))

        by_rank = [n for n, w in sorted(hits, key=lambda h: (rank[h[1]], h[0]))]
        by_line = [n for n, _ in sorted(hits, key=lambda h: h[0])]
        assert by_rank == by_line, (
            "RANKED has stopped coinciding with rank order -- if that was "
            "deliberate, this test and the comment above it are now wrong"
        )


class TestBigFile:
    def test_is_a_hundred_lines_and_over_a_small_ceiling(self, big_file, ctx) -> None:
        assert big_file.total_lines == 100
        assert big_file.size_bytes > 64          # the ceiling Task 3's test sets
        text = _read(ctx, big_file.path)
        assert text.split("\n")[2] == "line 3"   # 1-based offsets land here
        assert len(text.encode("utf-8")) == big_file.size_bytes


class TestFlat:
    def test_no_tex_file_carries_a_sectioning_command(self, flat_ctx) -> None:
        with flat_ctx.session() as session:
            task = session.get(AgentTask, flat_ctx.task_id)
            entries = session.exec(
                select(FileEntry).where(
                    FileEntry.project_id == flat_ctx.project_id,
                    FileEntry.type == "file",
                )
            ).all()
            for entry in entries:
                if entry.file_url or not entry.name.endswith(".tex"):
                    continue
                text = file_content(session, task, entry)[0]
                # B6 is "reports no sectioning, not no match". If any fixture
                # file sneaks in a heading, B6 silently tests the opposite.
                for command in ("\\part", "\\chapter", "\\section",
                                "\\subsection", "\\subsubsection"):
                    assert command not in text


class TestBigSearch:
    def test_three_tex_opens_with_the_heading_on_line_one(self, big_search_ctx) -> None:
        first = _read(big_search_ctx, "chapters/three.tex").split("\n")[0]
        # A scope from outline() names a heading's line. If the heading is not
        # line 1, `section_range` raises ToolError and B8 fails in setup.
        assert first == r"\section{Widgets}"

    def test_three_tex_holds_exactly_three_lowercase_widget_hits(self, big_search_ctx) -> None:
        text = _read(big_search_ctx, "chapters/three.tex")
        # Exactly three, and the heading says `Widgets` so the lowercase
        # pattern does not match it. B8 asserts this number directly.
        assert text.count("widget") == 3
        assert "Widgets" in text

    def test_widget_appears_widely_enough_for_the_scoping_contrast(self, big_search_ctx) -> None:
        total = sum(_read(big_search_ctx, f"chapters/{n}.tex").count("widget")
                    for n in ("one", "two", "three", "four", "five"))
        # B8 needs an unscoped search to return far more than the scoped three.
        assert total >= 20

    def test_every_chapter_is_at_least_four_kilobytes(self, big_search_ctx) -> None:
        for name in ("one", "two", "three", "four", "five"):
            text = _read(big_search_ctx, f"chapters/{name}.tex")
            # Load-bearing for B17: on a toy fixture the outline and hit reprs
            # alone exceed the chapters, so the reduction assertion fails
            # against a correct implementation.
            assert len(text.encode("utf-8")) >= 4096, name

    def test_no_line_runs_past_two_hundred_characters(self, big_search_ctx) -> None:
        for name in ("one", "two", "three", "four", "five"):
            for line in _read(big_search_ctx, f"chapters/{name}.tex").split("\n"):
                # Above ~800 chars a five-line passage IS the chapter, and
                # B17's reduction stops holding.
                assert len(line) <= 200, name
