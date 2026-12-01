# Phase 3 — gate evidence

One row per acceptance test in
[`phase-3-the-graph-and-the-brakes.md`](phase-3-the-graph-and-the-brakes.md). A
row without evidence means Phase 3 is not done and Phase 4 does not start.

Paths are relative to `backend/`. **The model is stubbed in every row below.**
That is the spec's rule (§14) and it is what lets 740 tests run with no API key.
The one thing a stub cannot prove is a cache *hit* — it returns whatever usage
it was scripted with — so that is the single real run, still outstanding and
recorded as such at the bottom.

## The two runs

```
$ cd backend && pytest -q
740 passed, 1 skipped, 7 deselected, 1 warning in 231.55s (0:03:51)

$ cd backend && pytest -m texlive -q
7 passed, 741 deselected in 12.71s

$ cd backend && pytest tests/unit/agent/graph -q -rs
140 passed in 45.60s          <- ZERO skips
```

The one skip in the full run is
`tests/unit/agent/test_models.py::test_only_one_active_task_per_project`, which
asserts a partial unique index SQLite does not enforce; it is a Postgres row and
it says so.

The graph suite's **zero** skips is itself a gate. Three tests
(`test_act.py` ×2, `test_envelope.py` ×1) were written before the graph existed
and self-skipped on `hasattr(src.agent.graph, "run_task")`. They armed when
Task 9 landed `run_task` and passed unmodified. A phase that ended with those
three still skipped would have had its integration proof switched off.

No migration. Every column this phase writes — the four token counters,
`cost_microdollars`, `tool_args_sha256`, `result_sha256`, `duration_ms`,
`error`, `halt_reason`, `review_expires_at`, `deadline_at`, `summary` — already
existed on `agent_tasks` and `agent_steps` from Phase 1. That was verified
against `models.py` while planning rather than assumed.

## C1–C23

| # | Claim | Proven by | Observed |
|---|---|---|---|
| **C1** | `act` runs exactly one tool call per execution | `test_act.py::test_act_executes_exactly_one_call_and_queues_the_rest` | Three pending calls → one tool step, two left in `pending_tool_calls`. Counted on `tool_name is not None`: every tool writes its own row and so do `plan`/`observe`/`finalise`, so a bare `len(steps)` would fail against correct code. |
| **C1b** | Every `tool_use` is answered in ONE user turn | `test_act.py::test_every_tool_use_is_answered_in_one_user_turn` | Three ids used, three answered, in a single user message. Asserted over the request the stub received — one `tool_result` per `act` is a 400 no stub can raise. |
| **C2** | A node interrupted mid-tool re-runs at most one tool | `test_act.py::TestReplay` | The executed call is not executed again. Duplicate transcript rows are **expected** and documented: `seq` is `max+1`, so the guard stops the side effect, not the row — which is why the detectors dedupe before counting. |
| **C3** | A replayed compile returns the recorded result | `test_act.py::TestReplay::test_a_replayed_compile_returns_the_recorded_result` | No second `compile_jobs` row; the recorded result comes back projected onto `CompileOutcome`'s fields, so the superset `tool_output` (which carries `diagnostic_sha256`) cannot leak into the model's answer. |
| **C4** | A refusal halts the run readably | `test_model.py::test_a_refusal_is_detected_without_reading_content`, `test_plan.py` | `stop_reason == "refusal"` with empty content **and `stop_details = None`** → `halt_reason` prefixed `refusal:`, nothing reads `content[0]`. The None is the point: detecting a refusal via `stop_details` truthiness passes a happier fixture and fails this one. |
| **C5** | `response.content` is appended whole | `test_model.py`, `test_plan.py` | An **empty-text** thinking block survives in order. That is the shape production returns (`thinking.display` defaults to `"omitted"`), so a `[b for b in content if b.text]` filter passes every other test in the phase and fails only here. |
| **C6** | Cache breakpoints respect all three limits | `test_model.py::test_cache_breakpoints_respect_all_three_documented_limits` | ≥2 and ≤4 markers, no two more than 20 blocks apart, last within 20 of the end. The **lower** bound is load-bearing: the first draft asserted only `<= 4` plus an `all()` over `zip(marked, marked[1:])`, which is `all([])` for one marker — so an implementation placing none passed. |
| **C7** | Each hard ceiling halts with its own `halt_reason` | `test_ceilings.py` (parametrised ×4) | `max_iterations:`, `max_compiles:`, `max_tokens:`, `deadline:` — each leads with its own name, so Phase 5 branches on a prefix rather than parsing prose. |
| — | A ceiling fires from the **row**, not from memory | `test_ceilings.py::test_a_ceiling_fires_from_the_row_not_from_memory` | Row one under the limit, state's counter at zero → halts. Mutating to an in-memory comparison fails **only** this test and leaves the four above green, which is exactly why it exists: a resumed run would otherwise get its whole budget back, once per crash. |
| **C8** | `RemainingSteps` exits before `GraphRecursionError` can | `test_graph.py::test_remaining_steps_exits_before_a_recursion_error_can` | Routes to `finalise` with `halt_reason == HALT_STEP_BUDGET`; no `GraphRecursionError` escapes. Asserts the **specific** reason, not merely non-None — `run_task`'s catch-all would otherwise make it pass on the very crash it rules out. |
| **C9** | A brake is not a failure | `test_finalise.py::TestC9`, `test_end_to_end.py` | Ceiling + pending edits → `awaiting_review` with the reason recorded; empty overlay → `failed`. Both set `finished_at`. |
| **C10–C13** | The four no-progress detectors fire | `test_progress.py` | Repeat, repeat-with-error, A/B alternation at 6, and three compiles with an identical diagnostic signature. |
| **C13** | …over the **full** diagnostic set | `test_compiling.py::test_records_a_signature_over_the_whole_diagnostic_set` | The signature had to be **built**: `run_compile` wrote only `error_count` and `read_log` wrote a count, and `_read_log` truncates to the ranked top-N this test forbids hashing. Hashed over the whole `parse_log` set, so progress below the display cut is not read as stagnation. |
| **C14** | Identical args, differing results does NOT trip | `test_progress.py` | Four reads of changing content → no brake. That exact false positive had to be fixed in a shipped detector, so it has a test here. |
| **C15** | A decreasing error count trips NOTHING | `test_progress.py` | `no_progress()` returns None **while an individual detector fires on the same rows** — the second clause is what discriminates. The exemption is global (§8), not inside `stagnant_diagnostics`, or an agent clearing fifty errors one at a time is still halted by `repeated_calls`. |
| **C16** | First stall nudges, second halts | `test_ceilings.py::TestC16TheSoftBrake` | Trip 1 → `halt_reason` None, `stalls` 1, "already tried" appended; trip 2 → halts. Counter **resets** on progress, not decrements. A hard ceiling reports itself in preference to a stall. |
| **C17** | Tool results reach the model in a marked envelope | `test_envelope.py`, `test_act.py::TestTheEnvelopeIsActuallyWired`, `test_graph.py` | Marked, capped, control-stripped, tabs and newlines kept. Asserts the envelope is **present**, never that an injection string is absent — the latter would claim a guarantee this does not provide. Our own error prose is deliberately left unwrapped. |
| **C18** | All four counters per step, cost from `Settings` | `test_plan.py`, `test_end_to_end.py` | Priced with **non-default** settings (7.0/31.0/2.0/0.5). The defaults would pass against an implementation that ignores its `settings` argument and reads module constants — the one mistake the wrapper forbids. |
| **C19** | The package imports with no key | `test_harness.py`, `keyless_settings()` | `env -u ANTHROPIC_API_KEY` is **not** the gate and does not work: `Settings` reads `.env`, which holds the key. Verified. `Settings(_env_file=None)` also raises (`s3_bucket_name`/`s3_region` are required and live only in `.env`), so the fields are passed explicitly. `build_client` raises naming `ANTHROPIC_API_KEY`. |
| **C20** | Suites green with no model call | the two runs above | No test anywhere constructs a real client — `grep -rn "anthropic.Anthropic("` over `tests/` returns nothing. |
| **C21** | The request is the one we meant | `test_model.py::test_the_request_shape_is_what_opus_5_accepts` | `claude-opus-5`, adaptive thinking, `output_config.effort`, and **none** of `budget_tokens`/`temperature`/`top_p`/`top_k`. No `max_tokens` assertion: `>= floor` is satisfied by equality and discriminates nothing. |
| — | …and **carries** what the model needs | `test_tool_specs.py` (7 tests) | The counterpart C21 lacked. All nine tools declared, `system` sent, the system block cached, the specs checked against the real signatures in both directions, and the cached prefix over 1,024 estimated tokens. See "The gap this phase nearly shipped" below. |
| **C22** | A cancelled task halts on the next `observe` | `test_ceilings.py` | Status re-read from the row; `halt_reason` prefixed `cancelled:`. `finalise` then **keeps** `cancelled` rather than deciding status off the overlay — otherwise the user who pressed cancel is told the run failed. |
| **C23** | The wall-clock deadline has a source | `test_graph.py` ×2 | `run_task` derives `deadline_at` from `agent_max_wall_seconds` when NULL and **leaves a non-NULL value alone** (a submit-time snapshot is the limit the run started under). Without this the brake compares against NULL and never fires. |
| — | One whole run, end to end | `test_end_to_end.py` (8 tests) | read → edit → compile → read_log → finish, against real tools, the real overlay and a real `compile_jobs` row. `seq` contiguous from 1, the edit staged and **absent from `file_snapshots`**, `awaiting_review`, four counters totalled, one compile, five model calls for four tool calls, and `system` byte-identical across all five. |

## What this phase nearly shipped, and what caught it

Recorded because the pattern matters more than the individual bugs.

**Four things were built, tested, mutation-verified — and wired to nothing.**
One file per task made the plan's parallel-safety claim true and left every
*seam* unowned: the envelope had no caller, the no-progress detectors had no
caller, `plan` defaulted `tools` to `[]`, and `SYSTEM_PROMPT` was a frozen
constant nothing sent. A production run would have met a model that had been
given no instructions and told that no tool existed — with the entire suite
green.

The root cause is sharper than "nobody owned integration". Every test here runs
against a stub that accepts any request, so the only test inspecting what we
send was C21 — and C21 asserts **absence**. Absence assertions catch adding
something wrong. **Presence** assertions catch never wiring something at all,
which under a stub is the only failure a test can see. `test_tool_specs.py` is
the correction, and the three mutants reproducing the original gaps each fail
exactly one of its assertions.

**Two columns had no writer**, the same shape as `deadline_at`:
`review_expires_at` (so Phase 4's sweeper would never expire a review, and a
halted run would hold the project's only active slot for ever) and `summary`.
Both belong to `finalise` per `design.md:142` and `:539`.

**A failed tool call left no step row at all.** `agent_steps` promises "a failed
step is a row with `error` set, not a missing row" (`models.py:122`) and it was
untrue: a tool raises inside its own transaction, so the rollback takes
`record_step` with it. Probed directly — four failing `read_file` calls, zero
rows. That broke §10's reconstructability and left `repeated_errors` nearly
dead, since it keys on an `error` nothing wrote.

**The last model turn was never counted.** Found by `test_end_to_end.py` on its
first run: `plan` routes straight to `finalise` when no tool calls come back, so
the final turn's tokens never reached `observe`, the only thing that totals them.
Every run under-reported its cost by its last turn — the figure Phase 5's spend
cap reads. No single-node test could have found it: `observe`'s own tests assert
it totals what it is *given*, and they are correct.

The plan itself was reviewed before any code was written, and that review found
**19 defects** — nine critical, including four acceptance tests that could not
fail for the reason they claimed. Phase 1 found eight plan defects
mid-execution, at a fix round each.

## The one real run

Everything above is stubbed, by design. A cache *hit* is the single claim no
stub can support, because `cache_read_input_tokens` is whatever the stub was
scripted with. So one run, against `claude-opus-5` with the real key, on a
throwaway project holding a `main.tex` with two misspellings and the prompt
*"There are two spelling mistakes in main.tex. Find them and fix them with
edit_file. Do not compile."*

```
model: claude-opus-5   effort: high   max_tokens/call: 16,000

                    RUN 1            RUN 2
status              awaiting_review  awaiting_review
halt_reason         None             None
iterations_used     3                3
compiles_used       0                0
input_tokens        8                8        (uncached remainder)
cache_creation      419              785
cache_read          12,003           11,635   <-- the Gate 3 number
output_tokens       406              441
cost_microdollars   18,811           21,789   ($0.019 / $0.022)
retrieval_tokens    467              467
```

Transcript, identical in both runs, `seq` contiguous 1–12:

```
 1. plan      plan  cache_read=2,789
 2. tool      list_files
 3. observe   observe
 4. plan      plan  cache_read=2,789
 5. tool      read_file
 6. observe   observe
 7. plan      plan  cache_read=2,900
 8. tool      edit_file
 9. tool      edit_file
10. observe   observe
11. plan      plan  cache_read=3,165
12. finalise  finalise
```

One overlay row, both edits folded into it, and the project untouched:

```
main.tex  op=edit  status=pending
   'This dcoument studies' -> 'This document studies'
   'The oppening section'  -> 'The opening section'
project untouched: True
```

What this shows that no stubbed test could:

- **Caching works.** `cache_read` is nonzero on every turn, including the first
  turn of a *fresh* run — run 2's step 1 reads 2,789 tokens it never wrote,
  which is run 1's `tools` + `system` prefix. That is the direct evidence the
  breakpoint placement is right, and the reason `system` and `tools` share one
  marker. `input_tokens` of **8** is the whole point: the uncached remainder is
  almost nothing.
- **Steps 8 and 9 are the C1/C1b path in production.** The model returned
  *two* `edit_file` calls in one response. `act` executed them one per
  execution, buffered both results, and `plan` flushed them as a single user
  turn — one `observe` for the pair, and no 400.
- **A real refusal path was exercised accidentally and worked.** The first
  attempt at this run failed on an API 400 (below). It produced
  `status=failed` with a readable `halt_reason`, a terminal task, and an
  untouched project — not a hang and not a task stuck `running`.

### What the real run found, that 748 stubbed tests could not

The first attempt failed on every request:

```
tools.3.custom.input_schema: JSON schema is invalid.
It must match JSON Schema draft 2020-12
```

`search`'s `scope` used `"items": [schemaA, schemaB]` — draft-04's tuple
syntax. Draft 2020-12 requires `items` to be a *single* schema and spells
tuples `prefixItems`. The rejection is per-**request**, not per-tool, so one
malformed schema made **every tool call in the system impossible**.

No stub could see it: a stub does not validate what it is handed. The
signature-correspondence test passed too, because the property name was correct
and only its *shape* was wrong. This is the sharpest instance of the pattern
this phase kept hitting — the suite verified everything except whether the API
would accept what we built. `test_tool_specs.py::test_no_schema_uses_a_construct_draft_2020_12_rejects`
now walks every nested schema for the draft-04 form, and fails if it returns.

## Carried into Phase 4

- `seq` is `max+1`, so a replay writes a second transcript row. The replay guard
  stops the side effect, not the row; idempotent `seq` is Phase 4's, and
  `models.py` already says so.
- `awaiting_review` is **not** in `TASK_TERMINAL_STATUSES`, so `run_task` can
  return an active task (C9 by design). Phase 4 should branch on `finished_at`.
- `run_task`'s catch-all converts any exception into a halt, which also swallows
  a harness error. Every test going through `run_task` therefore pins the
  specific `halt_reason` prefix rather than asserting non-None.
- The step-budget halt skips the node, so it leaves no `agent_steps` row — a §10
  edge, on a path that should never be reached because the fuse sits above it.
- `STEPS_PER_ITERATION = 8` is a guess about parallel tool calls. It only sizes
  the fuse.
- `result_bytes` changed meaning during Phase 2's final fix round, so the first
  `retrieval_tokens` figures are not comparable with anything measured before it.
- `list_files` still loads every file's content before narrowing, and
  `outline`/`search` still resolve entries per file — real cost on a 300-file
  project, still deferred with intent.
- **Process:** give every seam an explicit owner, or a presence assertion per
  wiring, written into the plan. Three of five parallel tasks shipped something
  correct and unwired.
