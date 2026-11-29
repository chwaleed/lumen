# Phase 1 gate evidence

A row without evidence means the gate is not met and Phase 2 does not start.
Test names are unique across the suite, so `pytest -k <name>` finds each one.

| | Acceptance test | Proven by | Result |
|---|---|---|---|
| A1 | Staged edits reach the PDF | `test_a1_staged_edits_reach_the_pdf_without_touching_the_project` (`tests/integration/compiles/test_overlay_compile.py`, `-m texlive`) | PASS — real container, 12 KB `main.pdf`, `pdftotext` reads "Goodbye world" |
| A2 | Compile outside the task unaffected | `test_a2_a_compile_outside_the_task_is_unaffected` (same file) | PASS — PDF reads "Hello world", no "Goodbye" |
| A3 | Replacements compose in order | `test_a_second_edit_appends_and_composes` | PASS |
| A4 | Ambiguous/absent refused at write | `test_a_replacement_that_does_not_match_the_preview_is_refused`, `test_an_ambiguous_replacement_is_refused` | PASS |
| A5 | Clean accept matches the preview | `test_writes_a_snapshot_matching_the_preview`; end to end, `test_accept_makes_the_staged_bytes_the_real_file` | PASS |
| A6 | Human edit elsewhere is not a conflict | `test_applies_and_flags_that_it_differs_from_the_preview` | PASS |
| A7 | Same-region edit conflicts, writes nothing | `test_a_vanished_region_conflicts_and_writes_nothing` | PASS |
| A8 | Per-file accept survives one conflict | `test_one_conflict_does_not_sink_the_others` | PASS |
| A9 | Atomic within the subset | `test_nothing_persists_when_a_later_write_fails` | PASS |
| A10 | Project ceiling refused | `test_refuses_to_exceed_the_project_byte_ceiling` | PASS |
| A11 | Reject leaves no trace | `test_marks_rows_rejected_and_leaves_the_project_untouched`; end to end, `test_reject_leaves_the_project_exactly_as_it_was` | PASS |
| A12 | Undo restores by writing new rows | `test_restores_content_by_writing_a_new_snapshot`, `test_undo_never_deletes_a_snapshot`; end to end, `test_undo_returns_the_files_to_their_pre_accept_bytes` | PASS |
| A13 | Undo deletes a created file | `test_undo_deletes_a_created_file` | PASS |
| A14 | Undo refused when the file moved | `test_undo_is_refused_when_the_file_moved_after_accept`, `test_availability_is_rechecked_inside_the_transaction` | PASS |
| A15 | Suites green | `cd backend && env -u ANTHROPIC_API_KEY python -m pytest -q` → `425 passed, 1 skipped, 3 deselected`; `cd compile && TMPDIR="$HOME" LUMEN_SECOPT= ./verify.sh` → `passed 15, failed 0` | PASS |
| A16 | No model, no key, no network | `grep -rn "anthropic\|httpx\|requests" backend/src/agent/` → empty; the suite above ran with `ANTHROPIC_API_KEY` unset | PASS |

The 1 skip is `test_models.py`'s partial-unique-index check, which is enforced on
Postgres only. The 3 deselections are the `texlive` tests: the uploaded-asset
compile plus A1 and A2, deselected by default because CI cannot pull the 8.4 GB
image per run. They were run explicitly with `-m texlive` for this table.

## The integration proofs, and what each would catch

`tests/integration/compiles/test_overlay_roundtrip.py` is the no-Docker half of
the gate: it asserts the bytes latexmk would read rather than the PDF, so it runs
in every suite. Every mutation below was applied to `src/agent/` and reverted;
each failed exactly the test named.

| Wrong implementation | Caught by |
|---|---|
| `overlay_resolver` ignores the overlay (returns `None`) | `test_staged_text_reaches_a_compile_only_through_the_resolver`, `test_accept_makes_the_staged_bytes_the_real_file`, A1 |
| `entry_path` returns the basename, so `chapters/intro.tex` and `appendix/intro.tex` share one row | all four round-trip tests |
| Accept writes the file's current content instead of the re-applied preview | `test_accept_makes_the_staged_bytes_the_real_file` |
| `undo_task` is a no-op | `test_undo_returns_the_files_to_their_pre_accept_bytes` |
| Reject writes its preview to the project on the way out | `test_reject_leaves_the_project_exactly_as_it_was` |
| Staging writes a snapshot through to the project | A1 and A2 |
| A staged create never reaches the work directory (the resolver cannot see it) | `test_a_staged_create_reaches_the_work_directory` |
| A staged create overwrites a real project file of the same path | `test_a_staged_create_cannot_overwrite_a_real_project_file`, `test_an_extra_file_never_overwrites_a_real_project_file` |
| Accept or reject re-decides a run that is already terminal | `test_accepting_an_undone_run_does_not_complete_it_again`, `test_rejecting_an_accepted_run_does_not_unmake_it` |
| A folder is minted over a same-named file, breaking every later compile | `test_a_create_conflicts_when_a_file_holds_the_folder_name` |
