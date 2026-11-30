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
        locate(ctx, page=1)
        index.write_bytes(good)

        with Session(engine) as session:
            unreadable, answered = tool_steps_for(session, task_id)
        assert unreadable.tool_args_sha256 == answered.tool_args_sha256
        assert unreadable.result_sha256 != answered.result_sha256
