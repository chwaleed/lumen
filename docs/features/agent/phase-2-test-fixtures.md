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

**All of these are now built and committed**, in
`backend/tests/unit/agent/tools/conftest.py`, and their promises are pinned by
`backend/tests/unit/agent/tools/test_fixtures.py` — the exact widget counts, the
heading on line 1, the 4 KB chapters, the 200-character line cap. **No task
should need to edit `conftest.py`.** If one does, the fixture it needs is
missing from this contract and that is worth saying rather than working around.

`jobs` replaces the `_running`/`_queued` pair: `jobs.running(count=2)`,
`jobs.queued(agent_task_id=jobs.agent_task_id)`.

## `settle_next_job` has to run concurrently with `run_compile`

Task 8 found this and it is not obvious from the name. `settle_next_job` can only
settle a job that already exists, but `run_compile` blocks from the moment it
inserts — so it cannot be called before, and there is nothing to settle after.
A test must settle it *while* `run_compile` waits. Task 8 drives it from a daemon
thread, worker-style, which is also closer to what actually happens in
production:

```python
import threading

threading.Thread(target=lambda: settle_next_job(STATUS_SUCCESS),
                 daemon=True).start()
outcome = run_compile(ctx)
```

Recorded here so Tasks 9 and 10 do not rediscover it. The alternative — having
the fixture pre-settle a job that `run_compile` has not inserted yet — cannot
work, because the tool polls for the row it created itself.
