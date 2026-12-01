"""Phase 2's two carried-in findings, settled against the real tools.

Both are about what a run can be told AFTERWARDS. `locate` answered its
non-answering paths without leaving a transcript row, so a reconstructed run
could not show the agent had asked; `search` answered a scope that matched no
file with the same empty result as a scope that matched and found nothing, so
neither the agent nor the repeat detector could tell a wrong path from an
absent term. Neither is a crash, which is why neither showed up in Phase 2.

Written against the graph harness rather than `tools/conftest.py` because these
are Phase 3 rulings, and the third reconciliation -- the read ceiling -- is a
spec edit with no code and therefore no test.
"""
from __future__ import annotations

import dataclasses
import gzip
from pathlib import Path

from sqlmodel import Session

from src.agent.tools import locate, search
from tests.unit.agent.graph.conftest import tool_steps_for


class TestLocateRecordsEveryPath:
    def test_a_step_is_recorded_when_there_is_no_compile(self, graph_ctx) -> None:
        # `locate` recorded only on its answering path, so a run that asked
        # before any compile existed left no transcript row at all.
        ctx, engine, task_id = graph_ctx
        result = locate(ctx, page=3)
        # It RETURNS; it does not raise. tools/test_locate.py pins that, so a
        # pytest.raises here would be a plan breaking shipped behaviour.
        assert result.reason is not None

        with Session(engine) as session:
            steps = tool_steps_for(session, task_id)
        assert [step.tool_name for step in steps] == ["locate"]
        # NOT `error`. Task 6's repeated_errors keys on (tool, args, error), so
        # recording a benign "you have not compiled yet" as an error feeds four
        # pre-compile locates straight into the error-repeat brake. The reason
        # is the answer, not a failure.
        assert steps[0].error is None
        assert "compile" in steps[0].tool_output["reason"].lower()

    def test_a_step_is_recorded_when_the_page_index_cannot_be_read(
            self, compiled_graph_ctx) -> None:
        # The other non-answering return: a settled compile whose synctex is
        # not readable. Overwritten with something that is not gzip, which is
        # what a killed compile can leave behind.
        ctx, engine, task_id = compiled_graph_ctx
        index = (Path(ctx.settings.compile_output_dir) / str(ctx.project_id)
                 / "agent" / "main.synctex.gz")
        index.write_bytes(b"not gzip at all")

        result = locate(ctx, page=1)
        assert result.positions == []
        assert "could not be read" in result.reason

        with Session(engine) as session:
            steps = tool_steps_for(session, task_id)
        assert [step.tool_name for step in steps] == ["locate"]
        assert steps[0].error is None

    def test_the_two_non_answering_paths_do_not_hash_alike(
            self, compiled_graph_ctx) -> None:
        """A recorded step the detector cannot distinguish is no better than none.

        Both paths return an empty `positions` with `stale` True, so a digest
        taken over the positions alone -- or over the `tool_output` summary --
        would make "you have not compiled" and "the index is corrupt" the same
        step. Four of either would then look like four of one.

        One locate per ITERATION since D14: the arguments are identical, so two
        in one iteration now upsert into one row -- and the detectors only ever
        compare across iterations anyway, because `_without_replays` collapses
        within one.
        """
        ctx, engine, task_id = compiled_graph_ctx
        index = (Path(ctx.settings.compile_output_dir) / str(ctx.project_id)
                 / "agent" / "main.synctex.gz")
        good = index.read_bytes()
        index.write_bytes(b"not gzip at all")
        locate(ctx, page=1)
        # Re-gzipped with an empty document: a readable index that simply has
        # no record for page 1, which is the answering path's empty result.
        index.write_bytes(gzip.compress(b"SyncTeX Version:1\n"))
        locate(dataclasses.replace(ctx, iteration=1), page=1)
        index.write_bytes(good)

        with Session(engine) as session:
            unreadable, answered = tool_steps_for(session, task_id)
        assert unreadable.tool_args_sha256 == answered.tool_args_sha256
        assert unreadable.result_sha256 != answered.result_sha256
class TestScopeMatched:
    def test_a_scope_matching_no_files_is_distinguishable_from_no_hits(
            self, graph_ctx) -> None:
        # Both return zero hits. Only one of them means the agent's path was
        # wrong -- and an empty result it cannot tell apart is exactly what the
        # repeat detector counts four times before anything halts.
        ctx, _, _ = graph_ctx
        missing = search(ctx, "x", scope=("chapters/nope.tex", 1))
        assert missing.hits == []
        assert missing.scope_matched == 0

        # `scope` is (path, heading_line) or (path, (start, end)) -- search.py's
        # `second` branch. Line 1 of main.tex is its \section, which is the
        # heading form a scope from outline() carries.
        present = search(ctx, "zzz-not-present", scope=("main.tex", 1))
        assert present.hits == []
        assert present.scope_matched == 1

    def test_an_unscoped_search_reports_every_file_it_read(self, graph_ctx) -> None:
        # Without a scope every source file is selected, so the field stays
        # meaningful rather than being 0 or None on the common path -- the graph
        # branches on zero-with-a-scope-set and must not see a sentinel.
        ctx, _, _ = graph_ctx
        assert search(ctx, "the").scope_matched == 2

    def test_the_count_is_files_selected_and_not_files_with_hits(
            self, graph_ctx) -> None:
        """The distinction the whole field exists for.

        A scope that resolved to a real file and found nothing must read as 1,
        not 0: counting only files that produced a hit would collapse it back
        into the empty result it is meant to be told apart from.
        """
        ctx, _, _ = graph_ctx
        assert search(ctx, "zzz-not-present").scope_matched == 2
