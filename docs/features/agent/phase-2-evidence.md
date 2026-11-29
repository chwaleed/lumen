# Phase 2 — gate evidence

One row per acceptance test in
[`phase-2-the-nine-tools.md`](phase-2-the-nine-tools.md). A row without evidence
means Phase 2 is not done and Phase 3 does not start.

Paths are relative to `backend/`. `-m texlive` marks a row proven only by a test
that needs Docker and the TeX Live image; those are deselected from the default
run, which is correct — they are opt-in, not optional.

## The two runs

```
$ cd backend && python -m pytest -q
571 passed, 1 skipped, 7 deselected, 2 warnings in 175.91s (0:02:55)

$ cd backend && python -m pytest -m texlive -q
7 passed, 572 deselected, 1 warning in 10.59s
```

`ANTHROPIC_API_KEY` was unset for both (`env -u ANTHROPIC_API_KEY`). The one
skip is `tests/unit/agent/test_models.py::test_only_one_active_task_per_project`,
which asserts a partial unique index SQLite does not enforce; it is a Postgres
row and it says so.

## B0–B18

| # | Claim | Proven by | Observed |
|---|---|---|---|
| **B0** | An agent compile sees the overlay, through the **worker** | `tests/integration/compiles/test_worker_overlay.py::test_b0_an_agent_job_typesets_its_staged_edit_and_create`, `::test_b0_a_human_job_on_the_same_project_sees_its_own_files` | `-m texlive` green. The agent's PDF holds `Goodbye world` and the staged create; the human's holds `Hello world` and neither. Snapshots unchanged. |
| **B1** | `list_files` returns structure, never content | `tests/unit/agent/tools/test_files.py::TestListFiles` (7 tests) | Green. Paths project-relative, `fig.png` flagged `is_asset`, no file text in the result. |
| **B2** | `read_file` reads through the overlay | `test_files.py::TestReadFile::test_reads_through_the_overlay`, `::test_another_task_does_not_see_this_overlay` | Green. This task sees `Goodbye world`, the snapshot still says `Hello world`, a second task reads the snapshot. |
| **B3** | An over-ceiling whole-file read is refused, not truncated | `test_files.py::TestReadFile::test_a_whole_file_read_over_the_ceiling_is_refused_not_truncated`, `::test_a_paged_read_of_the_same_file_succeeds` | Green. The refusal names the ceiling and the file's length; no partial content returns; paging the same file works. |
| **B4** | The read set records the whole-file hash even for a partial read | `test_files.py::TestReadFile::test_the_hash_is_of_the_whole_file_even_on_a_partial_read` | Green. `content_sha256` on the step equals the hash of the whole file at that version. |
| **B5** | `outline` returns every sectioning level with its label | `test_outline.py::TestParseOutline` (15 tests), `::TestOutlineTool::test_spans_several_files_with_project_relative_paths` | Green. All five levels in document order, starred forms included, `label` `None` where absent, commented-out headings excluded. |
| **B6** | An unsectioned document reports "no sectioning", not "no match" | `test_outline.py::TestOutlineTool::test_reports_no_sectioning_rather_than_no_match` **and** `tests/integration/agent/test_tools_roundtrip.py::TestDegradation::test_no_sectioning_falls_back_to_flat_search` | Green. `has_sectioning is False` with an empty list, and the integration row then **finds the term anyway** by flat search — which is what makes the two answers distinguishable in practice rather than only in the dataclass. |
| **B7** | `search` ranks by where the match landed | `test_search.py::TestRanking::test_heading_and_label_outrank_prose`, `::test_ranking_beats_document_order`, `::test_index_entries_rank_with_labels` | Green. The second test stages content whose document order is the **inverse** of rank order, because `RANKED` alone cannot prove a ranking (`test_fixtures.py::TestRanked::test_ranked_alone_cannot_prove_a_ranking` pins why). |
| **B8** | Scoped search collapses the result set | `test_search.py::TestScoping::test_scoped_search_collapses_a_wide_result_set`, `::test_a_heading_scope_stops_at_the_next_section`, `::test_an_uncapped_search_reports_that_it_was_capped`; `test_tools_roundtrip.py::TestTwoStageRetrieval::test_b17_the_path_reaches_the_passage` | Green. 42 hits unscoped, exactly 3 inside the section, all from the scoped path. |
| **B9** | `search` reads through the overlay | `test_search.py::TestScoping::test_finds_a_term_only_present_in_the_overlay`; `test_tools_roundtrip.py::test_the_write_loop_closes` | Green. The integration test also asserts the **replaced** text is no longer findable, so the agent cannot edit the same line twice. |
| **B10** | `locate` maps a PDF page to source positions exactly | `tests/integration/compiles/test_locate_synctex.py::test_b10_locate_maps_page_two_to_the_file_that_produced_it`; `test_tools_roundtrip.py::test_the_write_loop_reaches_a_real_pdf_and_reads_its_own_diagnostics` | `-m texlive` green. Page 2 resolves into the file that produced it, project-relative. The roundtrip test additionally resolves page 1 of a compile it ran itself out of `work/agent-<task_id>/` and pages `read_file` to that line range. |
| **B11** | `locate` before any compile reports staleness, it does not guess | `test_locate.py::TestLocate::test_reports_no_compile_rather_than_an_empty_answer`, `::test_flags_stale_when_the_project_changed_after_the_compile`, `::test_an_absent_page_is_not_reported_as_uncompiled` | Green. No compile is a reason, not an empty list; a newer snapshot flags `stale`; another project's save does not. |
| **B12** | Both write tools enforce the refusal table in the tool | `test_writes.py::TestEditFile` (11 tests, including `::test_an_uploaded_asset_is_refused` and `::test_content_over_the_write_ceiling_is_refused`), `::TestWriteFile::test_a_path_outside_the_project_or_run_by_the_toolchain_is_refused` | Green. Zero matches names the string, several name the count, a self-overlapping needle is ambiguous (`count_overlapping`, not `str.count`), and every refusal asserts `_rows(...) == []` — no overlay row left behind. |
| **B13** | `write_file` refuses an existing path | `test_writes.py::TestWriteFile::test_an_existing_path_is_refused_and_told_to_edit`, `::test_stages_a_create_visible_to_a_compile` | Green. The refusal names `edit_file`; a nested new path stages and reaches a compile through `extra_files`. |
| **B14** | An agent compile gets its own slot and cannot starve the user | `tests/unit/compiles/test_service.py::TestClaimPartition` (3 tests) | Green. An agent job is claimable at the interactive limit; a second agent job waits while an interactive one claims; nothing is claimed when both partitions are full. |
| **B15** | A queue timeout is a retryable tool error, not a run failure | `test_compiling.py::TestCompileTool::test_a_queue_timeout_is_retryable_and_does_not_end_the_run`, `::test_a_timed_out_compile_still_consumed_its_capacity` | Green. `ToolError.retryable is True`, the task is not terminal, and the compile budget was spent on insert. |
| **B16** | `read_log` returns parsed diagnostics for this task only, never raw log text | `test_compiling.py::TestReadLog` (6 tests); `test_tools_roundtrip.py::test_the_write_loop_reaches_a_real_pdf_and_reads_its_own_diagnostics` | Green. Scoped on `agent_task_id`, capped, deduplicated, no raw text in `repr`. The roundtrip test reads a log a real container wrote and gets `Undefined control sequence` at **line 3** with the macro in `context` — actionable, and still records rather than log text. |
| **B17** | The two-stage retrieval path works end to end on a long document | `test_tools_roundtrip.py::TestTwoStageRetrieval::test_b17_the_path_reaches_the_passage`, `::test_b17_and_costs_a_fraction_of_reading_the_chapters` | Green. `outline()` → `chapters/three.tex:1` → scoped `search` → 3 hits → `read_file(offset, limit)` brackets the hit. Measured: **1,188 bytes spent against 22,758** for the three chapters whole (a 19× reduction, well inside `spent < whole / 3`), and against **6,061 bytes** for the same path unscoped. |
| **B18** | No model, no key, no network; suites green | `test_tools_roundtrip.py::test_b18_the_agent_package_names_no_model_and_no_http_client`; the two runs above | Green. The grep over `src/agent/**/*.py` for `anthropic\|httpx\|requests` returns nothing, asserted as a test so the invariant is re-checked on every run rather than by hand. |

## §4.2's degradation rows

The design says retrieval degrades rather than breaks. Each row is asserted, in
`tests/integration/agent/test_tools_roundtrip.py::TestDegradation`.

| Document | What holds | Test |
|---|---|---|
| Sectioned, with labels | `outline` carries the `\label`, and the label line sorts **first** in a scoped search because a name the author chose outranks prose about it | `test_sectioned_with_labels_keeps_the_label_signal` |
| Sectioned, no labels | the same three hits, in document order; `label` is `None` and nothing else changes | `test_sectioned_without_labels_still_finds_the_same_hits` |
| One long file, no sectioning | `has_sectioning is False`, then flat `search` **still finds the term** — by `path_glob` and by a `(path, (start, end))` span, the shape `locate` returns | `test_no_sectioning_falls_back_to_flat_search` |

The labelled row is built by reading `chapters/three.tex` with `read_file`,
inserting one `\label` line, and staging it with `write_file`. So the two rows
differ by exactly one line, the comparison between them is exact, and both
`outline` and `search` have to read through the overlay to see it at all.

## The write loop

No unit test spans it, and Phase 3's graph is this loop with a model choosing
the arguments.

| Step | Default suite (`test_the_write_loop_closes`) | `-m texlive` (`test_the_write_loop_reaches_a_real_pdf_and_reads_its_own_diagnostics`) |
|---|---|---|
| stage | `edit_file` reports `replaced == 1` | same |
| see it | `read_file` returns the staged text, `search` finds it at the right line and no longer finds what it replaced, the snapshot is untouched | same |
| compile it | `run_compile` settles against a stand-in worker in a thread; the job carries `agent_task_id` and `work_dir_for_job` is `work/agent-<task_id>` | a **real container**, driven by `run_once` from a thread. PDF holds `Goodbye world`, the snapshot still holds `Hello world`, and `work/<project_id>` does not exist |
| read it back | `read_log` is `[]` — diagnostics before any log is an empty list, not an error | `locate(1)` maps page 1 back to `main.tex` lines bracketing the edit; a second edit introducing `\nosuchmacro` fails the compile and `read_log` returns the parsed error at line 3 |

`settle_next_job` and `run_once` both run from a daemon thread, because
`run_compile` blocks from the moment it inserts and polls for the row it created
itself — there is nothing to settle before the call and no call left after it.
`phase-2-test-fixtures.md` records why.

## What these tests catch

Every test above was run against a deliberately wrong implementation before
being trusted. The mutant, and the test that failed:

| Wrong implementation | Caught by |
|---|---|
| `search` ignores `scope` entirely | 5 of the 7 default-suite tests, including both B17 tests |
| `search` ignores `path_glob` | `test_no_sectioning_falls_back_to_flat_search` |
| `read_file` ignores `offset`/`limit` | `test_b17_and_costs_a_fraction_of_reading_the_chapters` |
| `outline` never attaches a `\label` | `test_sectioned_with_labels_keeps_the_label_signal` |
| `classify_line` never returns `label`, so the rank collapses | `test_sectioned_with_labels_keeps_the_label_signal` |
| `has_sectioning` is always `True` | `test_no_sectioning_falls_back_to_flat_search` |
| the overlay read-through is gone, so the agent cannot see its own edit | `test_the_write_loop_closes` |
| an agent job materialises without the overlay (the Phase 1 defect) | the `texlive` roundtrip: the PDF reads `Hello world` |
| an agent job compiles in `work/<project_id>` | the `texlive` roundtrip: that directory exists |
| `locate` cannot map a work-directory path back to a project path | the `texlive` roundtrip: `positions` is empty |

### One threshold that did not discriminate, and what replaced it

The brief's B17 assertion is `spent < whole / 3`. On this fixture it passes
against a `search` that ignores `scope` completely: three chapters are 22,758
bytes, so the budget is 7,586, and the same path with an unscoped search — 42
hits instead of 3 — costs 6,061, under the budget. The reduction would have been "proven" by a number that holds
whether or not the second stage narrows anything, which is the exact failure
mode this project has now caught a dozen times.

`spent < whole / 3` is kept, because it is the claim the design makes. The test
also asserts `spent < flat_spent / 3` — the scoped path against the unscoped one
on the same budget — which is the assertion that fails when `scope` is ignored.
Both numbers are in the test, with the measurement in a comment, so the next
reader does not have to re-derive why one alone was not enough.

## Deferred, deliberately

§1.1's two instruments — `retrieval_tokens` and `retrieval_missed` — are
Phase 3's: they are columns on `AgentTask` already, and the graph is what can
accumulate them. Phase 2's part is done and is what makes them computable:
`outline`, `search`, `read_file`, `locate` and `read_log` each record
`result_bytes` in their step's `tool_output`, so the cost of retrieval can be
summed after the fact instead of by re-running the tools.
