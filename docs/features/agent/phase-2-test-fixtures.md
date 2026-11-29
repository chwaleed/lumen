# Phase 2 — the shared test fixtures

Every test body in `phase-2-the-nine-tools.md` is written against these names.
They live in their own file because a task brief is extracted from one task's
section, so a table in the plan's preamble is invisible to the implementer who
needs it — which is how Task 2 came to be dispatched without it.

Define them in `backend/tests/unit/agent/tools/conftest.py`. Task 2 defines
`fixture`, `ctx`, `other_ctx` and `_nest`; each later task adds the ones it needs.

Every test body in this plan is written against these names. **The test bodies below are
illustrative of intent, not literal pytest: implement them as real functions taking these
fixtures as parameters.** Where a body references `ctx`, `task`, `session` or a helper, it
means the fixture of that name here.

| Fixture | What it is |
|---|---|
| `fixture` | `(settings, engine, project_id, entry_id, task_id)`. Project with `main.tex` = `Hello world`, `chapters/intro.tex` = `Chapter intro`, `appendix/intro.tex`, an uploaded `fig.png` with `file_url` set, and one `queued` task. Builds its own engine and `_engines.pop(url, None)` on teardown. |
| `ctx` | A `ToolContext` over `fixture`'s engine, carrying `settings` so tests can `model_copy` it. |
| `other_ctx` | A `ToolContext` for a **second task on the SAME project with a terminal status**. It must be terminal: the partial unique index allows one active task per project, and a different-project task would make `resolve_entry` raise instead of returning the snapshot — which is not what the overlay-isolation tests mean to assert. |
| `big_file` | A handle to `chapters/long.tex`, 100 lines of `line N`, with `.path` and `.size_bytes`. Over every ceiling any test sets. |
| `ranked_ctx` | A `ctx` whose `main.tex` is `RANKED` from Task 5. |
| `big_search_ctx` | Five chapters, `chapters/one.tex` … `chapters/five.tex`, **each ≥ 4 KB of filler prose in lines of ≤ 200 characters**. `widget` appears ~40 times across four of them. `chapters/three.tex` begins at **line 1** with `\section{Widgets}` and contains **exactly three** occurrences of lowercase `widget` inside that section. The heading says `Widgets` so the lowercase pattern does not match it — deliberate, so the count is three and not four. |
| `flat_ctx` | One file, no sectioning commands at all. For B6. |
| `repeated_ctx` | A `ctx` whose `main.tex` is exactly `a a a` — three non-overlapping matches, for the ambiguity and `replace_all` tests. |
| `overlapping_ctx` | A `ctx` whose `main.tex` is exactly `aaa`. `count_overlapping("aaa", "aa")` is **2**, so `edit_file` must refuse; `str.count` would have said 1 and edited the leftmost. |
| `compiled_ctx` | A `ctx` whose task already has one successful `compile_jobs` row with a real `synctex_path`, for `locate`. |
| `_nest(session, project_id, folder, name, content)` | Creates `folder/name` with a snapshot and returns the entry, creating the folder entry if absent. Same helper Phase 1's `test_overlay.py` defines — copy it, do not import across test trees. |
| `_settled_job(ctx, *, log, agent_task_id=...)` | Inserts a settled `compile_jobs` row with that log written to `output_path`. Defaults to this task; pass `agent_task_id=None` for a human compile. |
| `settle_next_job(status, *, error_count=0)` | Drives the next queued job to `status`, so `run_compile` returns instead of blocking. There is no worker in the unit suite. |
| `_running(session, project_id, *, count, agent_task_id)` / `_queued(...)` | Insert jobs in `running`/`queued` directly, for the claim-partition tests. Inserted rather than claimed, because claiming is the thing under test. |

The byte sizes in `big_search_ctx` are load-bearing, not decoration: B17 asserts that
two-stage retrieval costs a fraction of reading the chapters whole, and on a toy fixture
the outline and hit `repr`s alone exceed the chapters, so the assertion fails on a correct
implementation.

---

## Tasks

| # | Task | Acceptance tests | Needs Docker |
|---|---|---|---|
| **1** | **Wire the overlay into the compile worker** | **B0** | **yes** |
| 2 | Tool plumbing and `list_files` | B1 | No |
| 3 | `read_file` | B2, B3, B4 | No |
| 4 | `outline` | B5, B6 | No |
| 5 | `search` | B7, B8, B9 | No |
| 6 | `locate` | B10, B11 | B10 yes |
| 7 | `edit_file` and `write_file` | B12, B13 | No |
| 8 | `compile` and its own slot | B14, B15 | B14 yes |
| 9 | `read_log` | B16 | No |
| 10 | End-to-end proof | B17, B18 | Yes |

**Task 1 comes first and nothing else can be proven before it.** Phase 1 added
`content_resolver` and `extra_files` to `materialise_project`, and the compile worker
never passed either — the only callers in the repo are tests. So the overlay is reachable
from tests and from nothing else, and a real agent compile would typeset the project with
the staged edits absent. Gate 1's A1/A2 proved the function and not the path.

Task detail follows in the sections below. Each task's implementer receives only its own
section plus the Global Constraints and the inherited-contracts table.

