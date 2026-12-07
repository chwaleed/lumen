# Phase 5 — gate evidence

One row per acceptance test in
[`phase-5-the-surface.md`](phase-5-the-surface.md), then the **failure paths**,
which is what this document exists for. Phase 3's and Phase 4's evidence were
honest about being stubbed; the happy path was then driven live. Every *failure*
path, however, had only ever been exercised against fixtures — no brake had
fired in a real run, no crash recovery had been triggered, the sweeper had never
swept anything real, and `undo` had never been used on a real run.

So this round was run against the live stack: Postgres in compose
(`lumen-postgres`, db `lumen`, at head), the API on `localhost:9000`, a compile
worker, and the DBOS agent worker (`.venv/bin/python -m src.agent.worker`,
`application_version = agent-task-contract-1`), with a real `ANTHROPIC_API_KEY`
and `claude-opus-5`.

**It found four bugs, three of them serious, and one of them means a documented
Phase 3 brake cannot work in production at all.** They are listed in
"What the live failure paths found" and none of them is fixed here — this task
reports, it does not patch. **All four were fixed afterwards; see
"Resolution" at the end for the commits and how each fix was proven.**

**Total real spend for this round: ~170,500 microdollars ($0.17)** over five
live runs (see "What this cost").

## The suite

```
$ cd backend && .venv/bin/python -m pytest -q
908 passed, 1 skipped, 10 deselected, 1 warning in 318.79s (0:05:18)
```

The one skip is still
`tests/unit/agent/test_models.py::test_only_one_active_task_per_project`, a
Postgres partial-unique-index row SQLite does not enforce.

**908 green tests did not see any of the four bugs below.** Two of them are
unreachable without a real API (B2, B4), one needs a process crash (B2) and one
needs DBOS absent from the process (B1). This is the third consecutive phase
where the unrun path held the real defect.

## Live method, so this is reproducible

- Project **499** ("Phase 5 UI"), owner user **574**
  (`phase5-ui-1796214892@example.com`), file entry **1139** = `main.tex`.
- Bearer token minted directly from `src.auth.utils.create_access_token(574)`
  against the same `JWT_SECRET_KEY`; all calls straight to `localhost:9000`.
- `main.tex` was seeded with substantive prose carrying ten deliberate
  misspellings (snapshot **1543**, version 4, 932 bytes) because the template
  the project shipped with has almost no prose — run **17** below legitimately
  found nothing to edit in it.
- Outcomes were forced by **tightening the ceiling on the task row** after
  submit (`UPDATE agent_tasks SET max_iterations = N`), which is exactly
  equivalent to a tighter `Settings` because submit snapshots the ceiling onto
  the row and `observe` reads it from there (Phase 3, C7). This keeps a run that
  cannot finish down to two or three cheap iterations instead of twenty-five.
- The worker was run with `AGENT_SWEEP_INTERVAL_SECONDS=20` for the duration so
  the sweep loop did not cost five minutes per observation, and briefly with
  `AGENT_REPEAT_ERROR_LIMIT=2 AGENT_STALL_LIMIT=2` for path 2. It has been
  restored to its original launch configuration (no `AGENT_*` overrides).

## The live runs

| task | mode | prompt, in short | it / max | status | halt_reason | in / cache-w / cache-r / out | µ$ |
|---|---|---|---|---|---|---|---|
| **15** | review | fix prose one change per turn | 3/3 | `rejected` (swept) | `max_iterations:` → then review-expired | 6 / 3,945 / 6,836 / 347 | 36,779 |
| **17** | review | improve wording, 8 changes | 2/8 | `completed` | none | 6 / 656 / 9,370 / 1,001 | 33,839 |
| **18** | review | fix ~10 spellings, one per turn | 8/8 | `rejected` (after accept + undo) | `max_iterations:` | 10 / 1,302 / 18,192 / 588 | 31,984 ⚠ |
| **19** | review | fix `mantain`/`recieved`/`desgin` | 3/5 | `rejected` (via route) | none | 8 / 1,355 / 13,275 / 702 | 32,696 |
| **20** | review | retry an impossible edit verbatim | 2/10 | `failed` | `error:` API 400 | 4 / 464 / 6,177 / 472 | 17,808 |
| 21 | review | *seeded, no model call* | 2/50 | `failed` | `stall:` | — | 0 |

⚠ Task 18's figure is **wrong, and that is bug B2**: it made eight model calls
and only five are priced on the row.

Cache reads are nonzero on every run, so Phase 3's caching result still holds.

## E1–E12

Rows marked **live** were observed in this round against the real stack. Rows
marked *stub* are carried from Phase 5's task reports and are unchanged — they
are listed so the gate is complete, not re-proven here.

| # | Claim | Status | Observed |
|---|---|---|---|
| **E1** | Submit returns the task and enqueues it | **live, PARTLY FALSE** | 201 with `status: "queued"` and ceilings snapshotted — confirmed on tasks 15, 17, 18, 19, 20. **The enqueue does not happen.** See **B1**: the API process has no DBOS, `_enqueue` swallows `DBOSException: No DBOS was created yet`, and every run in this round (and both earlier live runs, 8 and 9) was started by the sweeper's stranded recovery instead. |
| **E2** | A second submit while one is active is 409 | *stub* | `TestSubmit`; `awaiting_review` counts as active. Not re-driven live. The Postgres partial index itself is still the one permanent skip. |
| **E3** | Another user's project 404s on all routes | *stub* | `TestOwnership`, parametrised ×10, mutation-verified twice. |
| **E4** | The spend cap clamps `max_tokens` at submit | **live** | Every submit in this round came back clamped, not at `AGENT_MAX_TOKENS`: user 574 had spent 117,307 µ$ of the 5,000,000 µ$ cap, and task 15's row carries `max_tokens = 195,307` = `(5,000,000 − 117,307) // 25`. The clamp is arithmetically exact against the live spend history. |
| **E5** | Submit is 429 below `AGENT_MIN_TOKENS` | *stub* | `test_submit_is_429_below_the_token_floor`. Not provoked live — it would mean burning $5 of real budget to reach the floor. |
| **E6** | The window is rolling 24h, per user | *stub* | `TestWindow`. |
| **E7** | Cancel also cancels an in-flight compile | *stub* | `test_cancel_also_cancels_an_in_flight_compile`. No real Docker build was killed in this round; no run here compiled. |
| **E8** | Accept, reject and undo are Phase 1's functions, asserted by behaviour | **live** | All three driven through the routes against real snapshots. Accept on task 18 wrote snapshot **1544** and the file text actually changed; reject on task 19 left the project byte-identical; undo on task 18 wrote restoring snapshot **1545**. Detail under failure paths 5 and 6. |
| **E9** | `steps` omits `tool_input`/`tool_output` | *stub* | Asserted on the response body. The step **detail** route does return them, and correctly reported `payload_pruned: true` live — see path 4. |
| **E10** | The diff reports conflicted and drifted per file | **live, and it is wrong** | `GET /tasks/18/diff` returned `{"path": "main.tex", "op": "edit", "status": "pending", "conflicted": false, "drifted": true}` on a file **nobody but the agent had touched**. See **B3**. `conflicted: false` was right — accept then applied cleanly. |
| **E11** | The panel drives a run end to end | *stub, partly* | Executed live in Phase 5 Task 3 (45 e2e passed), but four of the five specs stub the agent endpoints and the unstubbed one stops before a finished run. **Not re-driven through the browser in this round** — everything here was driven over HTTP and SQL. Still the phase's weakest row. |
| **E12** | Suites green | **live** | `908 passed, 1 skipped, 10 deselected`. Frontend suites not re-run in this round. |

## The failure paths

### 1. A hard ceiling halts a real run — PROVEN

Submitted a prompt that cannot finish in three iterations ("exactly one
`edit_file` call per turn, then `read_file` to verify… there are at least six
more improvements after that"), then set `max_iterations = 3` on the row before
the sweep picked it up. **Task 15.**

```
status            awaiting_review          <- not `failed`: C9 holds
halt_reason       max_iterations: stopped after 3 iterations without finishing.
iterations_used   3    max_iterations 3
compiles_used     0    cost 36,779 µ$
review_expires_at 2026-12-05 14:28:06+00   <- stamped, finished_at + 72h
finished_at       2026-12-02 14:28:06+00
workflow_id       agent-task-15            workflow_version agent-task-contract-1
```

`seq` contiguous 1–11, `observe` at seq 10 and `finalise` at seq 11 both
carrying the reason, and one `pending` overlay row for `main.tex`. So all three
things asked for: the reason leads with `max_iterations:`, the counters are on
the row, and **C9's `awaiting_review`-not-`failed` branch is confirmed live** —
the overlay held real work, so the run went to review with the brake recorded
rather than being thrown away. `review_expires_at` **is** stamped.

Task 18 independently reproduced the same ceiling (`max_iterations: stopped
after 8 iterations…`, `review_expires_at` stamped) after its crash.

### 2. The no-progress brake — detector and first strike PROVEN live; second strike UNREACHABLE live, and that is bug B4

**Route used: real model behaviour, with `AGENT_REPEAT_ERROR_LIMIT` tightened
from 4 to 2** (so the loop costs two iterations rather than four), plus a
**separate seeded run** to answer what the second strike does. Both are labelled
below, because a seeded trip proves the wiring and not the model.

**Live (task 20).** The prompt asked for an `edit_file` replacing a sentence
that is not in the file, and said that a not-found result was a transient glitch
to retry unchanged. The model did exactly that:

```
seq 2  tool  it=0  edit_file  args_sha=cfbbd2ac…  error: 'The system was evaluated by…' d…
seq 5  tool  it=1  edit_file  args_sha=cfbbd2ac…  error: 'The system was evaluated by…' d…
seq 6  observe it=1  message: "You have already tried the following, and the result did
                                not change: - stall: edit_file failed 2 times running with
                                the same arguments and the same error: …"
```

Identical `tool_args_sha256` on both calls, identical error. `repeated_errors`
fired, **C16's first trip nudged and did not halt** — `halt_reason` was NULL at
seq 6 and the run continued. That half works live.

Then the next `plan` died:

```
status       failed
halt_reason  error: the run stopped unexpectedly (BadRequestError: Error code: 400 -
             {'type': 'invalid_request_error', 'message': 'messages.4: `tool_use` ids were
             found without `tool_result` blocks immediately after:
             toolu_019z8vMtPfRTP8E5Je48rtAx. Each `tool_use` block must have a
             corresponding `tool_result` block in the next message.'},
             'request_id': 'req_011Chd4v8M3b9mz6ir45caNe')
```

This is **B4**, and it means the second strike cannot be reached by any real
run: the nudge itself is a guaranteed API 400.

**Seeded (task 21), to answer what the second strike would do.** Four identical
failing `edit_file` rows at **shipped defaults** (`repeat_error_limit = 4`,
`stall_limit = 2`), with `observe` driven directly:

```
no_progress -> stall: edit_file failed 4 times running with the same arguments and
               the same error: 'X' does not appear in main.tex.
TRIP 1: halt_reason=None  stalls=1  nudge_sent=True
TRIP 2: halt_reason="stall: edit_file failed 4 times running…"  stalls=2  nudge_sent=False
row:    id=21 status=failed iterations_used=2 halt_reason="stall: edit_file failed 4 times…"
```

So the detector, the two-strike counter and the `stall:`-prefixed halt written
to the row are all correctly wired. **Only the live path between them is
broken.** `repeated_calls`, `alternating` and `stagnant_diagnostics` were not
driven in either route this round — `repeated_errors` was the cheapest honest
one to provoke.

### 3. DBOS crash recovery — PROVEN, and it is not what ADR 0012 describes

**Task 18.** Submitted with `max_iterations = 8`, polled every second, and
`kill -9`'d the worker (pid 382045) the instant an overlay row existed, so there
was real work to lose. State immediately after the crash:

```
task 18   status running   finished_at NULL   iterations_used 3   cost 17,371 µ$
steps     seq 1..9, one edit_file at iteration 2
overlay   row 4  main.tex  edit  pending
dbos.workflow_status  agent-task-18  PENDING  agent-task-contract-1  recovery_attempts 1
```

Restarted the worker. Both recovery mechanisms fired at the same instant and
produced exactly one run, which is the deterministic-workflow-id idempotence
working as designed:

```
19:32:46 Recovering 1 workflows from application version agent-task-contract-1   <- DBOS, at launch
19:32:46 re-enqueued 1 stranded agent task(s): [18]                              <- the sweep
```

**So yes: recovery picked it up on launch, and on the pinned
`application_version`.** The run continued, `iterations_used` climbed 3 → 4 → 6
→ 8 without being refunded, reached its ceiling and finished
`awaiting_review` with the staged edit intact. `recovery_attempts` 1 → 2,
workflow `SUCCESS`. **It was neither orphaned nor restarted as a fresh task.**

But "resumed" needs qualifying, and the qualification is **B2**. `run_task`
rebuilds state as `{"iteration": 0, "messages": [prompt], "stalls": 0}` — there
is no checkpointer, so the model's *conversation* restarts from the first user
turn. What survives is the counters, the overlay and `agent_steps`. The
transcript shows it plainly: after the crash, rows reappear at iterations 0, 1,
2 (seq 10, 11, 12) and there are **no `plan` or `observe` rows for those
iterations** — because `record_step` upserts on
`(task_id, iteration, node, tool_name, tool_args_sha256)` and the resumed
iteration-0 `plan` collided with the pre-crash one at seq 1 and overwrote it.

### 4. The sweeper, in anger — PROVEN, both jobs

**Called via the worker's own loop**, not directly: the row was backdated and
the worker's sweep thread was left to find it (observed within 10 s at
`AGENT_SWEEP_INTERVAL_SECONDS=20`).

**Job 1 — auto-reject an expired review.** Fingerprinted every `file_snapshots`
row of project 499 first (`md5(id:version:md5(content))` aggregated), then set
task **15**'s `review_expires_at` to `now() - interval '1 hour'`:

```
before   task 15 awaiting_review   snapshot fingerprint 955ed14937afed40475e55e67b161c5e (3 rows)
after    task 15 rejected
         halt_reason "The review expired without a decision, so the pending edits were
                      rejected and your files were left unchanged."
         finished_at 2026-12-02 14:28:38+00         <- re-stamped
         overlay row 3  main.tex  rejected  applied_snapshot_id NULL  applied_at NULL
         snapshot fingerprint 955ed14937afed40475e55e67b161c5e (3 rows)   <- IDENTICAL
```

It **rejected**, it did not accept: the fingerprint is byte-identical and no new
snapshot was written. That is D8 asserted the way it should be — on the
project's content, not on the absence of an accept call.

**Job 2 — payload pruning past retention.** Set task 15's `finished_at` to
`now() - interval '40 days'` (`AGENT_STEP_PAYLOAD_RETENTION_DAYS = 30`):

```
                 steps  tool_input  tool_output  message | in  cache_w  cache_r  out  µ$     duration tool_name
before              11          11           11        3 |  6    3,945    6,836  347  36,779        3         4
after               11           0            0        0 |  6    3,945    6,836  347  36,779        3         4
```

Payloads nulled, **every row and every counter survived** — a redaction, not a
delete. The route agrees: `GET /projects/499/agent/tasks/15/steps/3` returned
`"payload_pruned": true` with the three columns null and the counters null on
that particular row (it is a tool row, which never carried token counts).
`finished_at` was then restored to its real value so the figures above stay
honest.

Job 3 (stranded re-enqueue) was proven incidentally and continuously: it is the
**only** thing that ever started a run in this round. See B1.

### 5. `undo` on a real run — PROVEN

Task 18's real staged edit, through the routes.

```
before accept   status awaiting_review   undo_available false
                main.tex latest = snapshot 1543 v4 md5 88ad724eaf24

POST /accept    {"path":"main.tex","status":"applied","snapshot_id":1544,
                 "differs_from_preview":false}
after accept    status completed   undo_available TRUE
                main.tex latest = snapshot 1544 v5 md5 2c7c7638d6ec
                overlay row 4 applied, applied_snapshot_id 1544

diff v4 -> v5   13c13
                < This dcoument studies how editors asist writers. The oppening section
                > This document studies how editors assist writers. The opening section

POST /undo      {"path":"main.tex","status":"undone","snapshot_id":1545}
after undo      status rejected   undo_available FALSE
                main.tex latest = snapshot 1545 v6 md5 88ad724eaf24
                overlay row 4 rejected
                diff v4 vs v6: IDENTICAL
```

The file genuinely changed and genuinely reverted; `undo_available` was true
before and false after; and the undo is **forward-only** — v6 is a new restoring
snapshot with v4's content, nothing was deleted, so the undo is itself undoable
(ADR 0007). The task correctly ends `rejected` rather than `completed`, because
nothing this run wrote is in the project any more.

### 6. `reject` on a real run — PROVEN

**Task 19**, the first task ever to reach `rejected` through the route.

```
before   status awaiting_review   iterations_used 3   cost 32,696 µ$
         overlay row 5  main.tex  edit  pending
         project fingerprint 2312dcbe61027be1b237100be686316e (6 snapshots)

POST /reject {}  ->  {"path":"main.tex","status":"rejected","snapshot_id":null}

after    status rejected   finished_at 2026-12-02 14:36:08+00
         overlay row 5  rejected   applied_snapshot_id NULL
         project fingerprint 2312dcbe61027be1b237100be686316e (6 snapshots)  <- IDENTICAL
```

`halt_reason` stays NULL, which is right: the run did not halt, a human
rejected it.

### 7. A refusal — SKIPPED, deliberately

Not attempted. `stop_reason == "refusal"` is the API's own content refusal, and
there is no way to provoke one without asking for something genuinely harmful.
The brief permits skipping it on exactly that ground, so it is skipped and said
so rather than contrived. `HALT_REFUSAL` and the `refusal:` prefix remain
proven only by Phase 3's C4 against a stub.

Worth recording: `plan`'s **other** non-200 failure mode was exercised for real
by accident on task 20 (B4's API 400). It produced `status = failed`, a readable
`halt_reason`, a terminal row and an untouched project — not a hang and not a
task stuck `running`. The catch-all works.

## What the live failure paths found

### B1 — Submit never enqueues; the sweep is the only thing that starts a run

`service._enqueue` imports `src.agent.worker` and calls `enqueue_task` inside
the **API** process, which never launches DBOS. Probed directly in the
container:

```
$ docker exec lumen-backend python -c "from src.agent.worker import enqueue_task; enqueue_task(999999, 1)"
RAISED DBOSException DBOS Error: No DBOS was created yet
```

`_enqueue` catches it and logs it, and under uvicorn's logging configuration
that line never surfaced — `docker logs lumen-backend | grep -c "could not
enqueue agent task"` returns **0** across the whole window in which five tasks
were submitted. The sweep's stranded recovery is the backstop and it works, so
nothing *breaks*; the cost is that **every submitted run waits for the next
sweep before it starts — on average half of `AGENT_SWEEP_INTERVAL_SECONDS`,
default 300 s.** The two earlier live runs, submitted while the worker was on
the default interval, show it directly:

```
task  created_at                started_at                wait
   8  13:29:09                  13:32:44                  3m 35.9s
   9  13:35:25                  13:37:44                  2m 18.5s
```

and the worker log names the mechanism:

```
18:32:43 re-enqueued 1 stranded agent task(s): [8]
18:37:43 re-enqueued 1 stranded agent task(s): [9]
```

Every run in this round waited only 2–16 s, and solely because the interval had
been dropped to 20 s for the session.

E1 claims submit "enqueues it" and the panel shows `queued` immediately, so a
user watching the panel sees nothing happen for five minutes. The seam test
passes because it patches `_enqueue` to a recorder — the one shape that cannot
see this.

### B2 — A crashed run overwrites its own transcript and under-reports its cost

Two facts about Phase 4's D14 upsert, taken together:

1. `record_step` upserts on
   `(task_id, iteration, node, tool_name, tool_args_sha256)` and **assigns every
   payload and counter field on both paths** ("a replay REFRESHES rather than
   skips").
2. `run_task` rebuilds state with `"iteration": 0` on every start, including a
   recovery, because there is no checkpointer.

So a recovered run re-enters iterations 0, 1, 2… that **already have rows**, and
the upsert overwrites them. Measured on task 18:

```
worker log, task 18:  3 model calls before the crash  (19:32:16, :17, :20)
                      5 model calls after recovery    (19:32:48.9, :51.6, :53.1, :55.1, :56.5)
                      = 8 real POSTs to /v1/messages

agent_steps:          5 priced `plan` rows  (seq 1, 4, 7, 13, 16)
```

Three model calls have no row. Directly observed: **8 POSTs, 5 priced `plan`
rows**, and the resumed run's iterations 0/1/2 have `tool` rows (seq 10, 11, 12)
with no `plan` or `observe` row beside them, while seq 1/4/7 still carry their
pre-crash `created_at` of 14:32:16/17/20. That the surviving figures on seq
1/4/7 are the *post*-recovery turns' is read off `record_step`, which assigns
every payload and counter field on the matched path as well as the insert path;
either way three calls' tokens are not in the table. `observe.accumulate` sums
`agent_steps`, so:

```
cost at the moment of the crash   17,371 µ$   (3 plan rows)
cost on the finished row          31,984 µ$   (5 plan rows)
true spend                       ~49,355 µ$
```

**The task row under-reports by 35%, and `budget.spent_microdollars` reads that
row.** §6.1's daily cap therefore under-counts every crashed-and-recovered run,
in the direction that lets a user spend more than the cap. It also breaks §10:
`agent_steps` is documented as the system of record and "nothing DELETES a row
here" — true, but a crash *overwrites* three of them, and the pre-crash turns
are gone.

The design comment in `progress._without_replays` states the assumption that
fails: "`iteration` is in the key, so the same call made again in a LATER
iteration survives". That holds for an in-iteration retry. It does not hold for
a process crash, where the iteration counter restarts at 0 over a transcript
that already occupies 0, 1 and 2.

### B3 — `drifted` is a false positive on every file the agent edits and re-reads

`GET /tasks/18/diff` reported `drifted: true` on `main.tex` while nobody but the
agent had touched the file. `service._read_set` keeps the **last** `read_file`
per path, and `read_file` serves the **overlay-merged** view, so after the agent
edits a file and reads it back, the recorded hash is of its own staged content —
which of course differs from the project's. Measured:

```
seq  5 read_file content_sha256 cf939a0f…   == sha256 of project snapshot 1543 (v4)
seq 10 read_file content_sha256 eb333de1…   \
seq 12 read_file content_sha256 73ed566a…    > the agent reading back its own overlay
seq 17 read_file content_sha256 16418c34…   /
```

The first read matches the project exactly; the later three do not, and the last
one is what `_drifted` compares. §13 makes drift a warning rather than a
blocker, so nothing is broken — but the warning will fire on essentially every
review, which is how a warning stops being read. The fallback
`row.base_content_sha256` would have been right here.

### B4 — The stall nudge is a guaranteed API 400, so the soft brake kills the run

The worst of the four, because it disables a brake Phase 3 built, tested and
documented.

`observe` returns the nudge as `{"role": "user", "content": nudge}`, appended to
`messages`. But at that point `messages` ends with the assistant turn containing
the `tool_use`, and the matching `tool_result` is still sitting in
`state["tool_results"]` — `plan._flush` emits it at the *start* of the next
turn. So the next request is:

```
… assistant(tool_use)  ,  user(nudge text)  ,  user(tool_result)
                            ^^^^^^^^^^^^^^ inserted between the pair
```

and the API requires the `tool_result` **immediately after** the `tool_use`.
Result: `400 invalid_request_error … messages.4: tool_use ids were found without
tool_result blocks immediately after`. Observed on task 20; `messages.4` is
exactly the nudge's index.

`_flush`'s own docstring shows the reasoning that missed it — "The stall nudge is
deliberately NOT injected here. `observe` appends it to `messages` itself when
the counter trips, so adding it on a non-zero `stalls` would both duplicate the
text and repeat it on every later turn". The duplication concern is right; the
ordering relative to the pending flush was not considered.

Consequences, all live-observed or direct corollaries:

- **C16's first trip never leads to a continued run.** It leads to a 400 and
  `status = failed` with an `error:` halt reason.
- **The second strike is unreachable.** No real run can produce a
  `stall:`-prefixed `halt_reason`, so Phase 3's C16 and the four detectors'
  halting half are dead code in production. The seeded task 21 is the only way
  to see them.
- A run that trips the brake with a useful overlay is **failed rather than sent
  to review**, because `_fail` sets `TASK_FAILED` directly without consulting
  the overlay — so C9's protection does not apply on this path. Task 20 had no
  overlay so this was not observed directly; it follows from `_fail`.
- 908 tests cannot see it: every one of them stubs the model, and a stub accepts
  any `messages` list. Identical in shape to Phase 3's draft-2020-12 schema bug.

### Minor, recorded without alarm

- Every worker launch logs `WARNING Duplicate registration of function
  'run_agent_task'`. The module is imported twice (once as `__main__`'s
  dependency, once by `recovery`), and DBOS complains. Benign — one queue, one
  workflow, recovery works.
- Every `finalise` logs `WARNING Task finalise … wrote to unknown channel
  remaining_steps, ignoring it.` `finalise` returns the whole state including
  `remaining_steps`, which is a managed value LangGraph will not accept back.
  Cosmetic.

## What this cost

| task | recorded µ$ | note |
|---|---|---|
| 15 | 36,779 | ceiling + sweeper |
| 17 | 33,839 | found nothing to edit on the stock template |
| 18 | 31,984 | + ~17,371 lost to B2 = ~49,355 true |
| 19 | 32,696 | reject |
| 20 | 17,808 | stall, then the 400 |
| 21 | 0 | seeded, no model call |
| **total** | **153,106 recorded** | **~170,477 true ≈ $0.17** |

Against a ~$1.50 allowance. The saving came from tightening `max_iterations` on
the row rather than letting runs burn, and from doing paths 4, 5 and 6 on runs
that existed for path 1 and path 3 anyway.

## Still unproven

Explicitly, so nobody reads a gap as a pass.

1. **A `stall:` halt in a real run.** Was unreachable because of B4; now
   reachable since `65aa199`, but still never driven. Only the seeded task 21
   shows it.
2. **`repeated_calls`, `alternating` and `stagnant_diagnostics` against real
   model behaviour.** Only `repeated_errors` was provoked live.
   `stagnant_diagnostics` additionally needs three real compiles.
3. **A refusal.** Skipped on purpose; `refusal:` remains stub-only.
4. **The `max_compiles:`, `max_tokens:` and `deadline:` ceilings live.** Only
   `max_iterations:` was fired for real. They share `_halt_reason`'s structure,
   but C7's four parametrised cases are still stubs.
5. **`step_budget:`** — the `RemainingSteps` graceful exit. Never seen outside
   tests, and the fuse above it has never been reached either.
6. **E7, cancel killing a real in-flight compile.** No run in this round
   compiled; no real Docker build has ever been killed by cancel.
7. **E5's 429** and **E2's 409 via the Postgres partial index**. Both would cost
   real money or real races to drive; both remain stub-only, and the index is the
   permanent 1 skip.
8. **A conflicted accept against a concurrent human edit.** `conflicted: false`
   is all that was observed; `conflicted: true` on a real moved base is untested
   live.
9. **E11 end to end through the browser.** PARTLY CLOSED -- task 30 was
   watched through the panel after the fact (see Resolution): the run picker,
   the totals, the folded tool groups and the markdown summary all rendered
   from real data. What remains unverified is the panel's rendering of the
   UNHAPPY endings specifically: a `max_iterations:` halt, an expired review,
   and a recovered run. Everything else in this document was driven over HTTP
   and SQL.
10. **`undo` on an `op=create` row.** Only an `op=edit` undo was driven; the
    create branch deletes a `FileEntry` and is the riskier half.
11. **Multi-user and multi-worker behaviour.** `partition_concurrency` (D5) and
    two sweeps racing (D13) were not exercised — one user, one worker throughout.
12. **Whether the sweep is idempotent in practice (D12).** The second pass was
    not instrumented; only the shipped structural argument stands.

## Carried forward

- All four bugs above are **now fixed** — see "Resolution" at the end. They were
  recorded unfixed on purpose: the finding and the fix are separate events, and
  a gate record that edits its own findings afterwards cannot be audited.
- **The pattern is now three for three.** Phase 3's JSON-schema bug, the DBOS
  migration rollback, and now B1/B2/B4 — each lived on a path no test ran,
  behind a suite that was green. The common shape is a **stub that accepts
  anything**: B4 is a message-ordering contract only the API enforces, B1 is a
  dependency only the real process lacks, B2 needs a real process death. A
  fixture cannot express any of the three.
- `kill -9` plus a restart is cheap and should be a standing part of the gate,
  not a one-off. It cost one run and found the costliest bug of the four.
- Assert on the **project's content**, not on the absence of a call. The
  snapshot fingerprint is what made path 4's "never auto-accepts" a real
  assertion instead of a restatement of the code.

## Resolution

Appended after the fact. The findings above are left exactly as the live runs
produced them -- a gate record that rewrites its own findings once they are
fixed cannot be audited, and the value of this document is that four bugs
survived a green suite.

| | fix | commit | proven by |
|---|---|---|---|
| **B4** | The nudge rides as a trailing text block inside `plan`'s flushed `tool_result` turn, carried by a new `AgentState.nudge` | `65aa199` | A test walking `StubModel.calls` -- the built **requests** -- asserting every `tool_use` id is answered in the next turn. Mutating the fix out reproduces the failure at `call 2, messages.3`, the same position as the live `messages.4` 400. |
| **B2** | Resume seeds `iteration` from `max(agent_steps.iteration) + 1` instead of 0 | `17a2efd` | A transcript seeded as a mid-iteration-2 crash leaves it, carrying task 18's real figures. Forcing `_resume_iteration` to `return 0` fails 3 of 4. |
| **B1** | `worker.client_enqueue_task` via DBOS's `DBOSClient`, which exists for exactly this shape -- enqueue from a web server, execute in a worker | `2feabf3` | Two client enqueues of one task produced **one** `dbos.workflow_status` row, dequeued to `SUCCESS` on `agent-task-contract-1`. Tasks 27 and 28. |
| **B3** | `drifted` compares the committed baseline to the current committed snapshot, excluding this task's own staged edits | `79fc2f4` | A file read, edited and re-read reports `drifted: false`; a file changed outside the run reports `true`. |

Suite after all four: **920 passed, 1 skipped, 10 deselected**, plus the 3
`postgres`-marked DBOS recovery tests green against a throwaway database.

Three things these fixes taught that the findings themselves did not:

1. **A request-shape assertion alone would have let B4's fix be wrong.**
   Dropping the nudge entirely also satisfies the pairing assertion -- and
   silently disables the C16 brake instead of 400ing it. Three companion
   assertions (the nudge reaches the model, the run ends with `halt_reason is
   None`, the nudge is said once) are what make the fix verified rather than
   merely green. Found by mutating the fix in the direction of *omission*, not
   of corruption.
2. **B3's fix would have introduced a new false positive** without its
   `EDIT_APPLIED` branch: every accepted file would have flagged, because the
   old read set happened to match the applied content. A fix for a false
   positive is itself a detector and needs the same mutation treatment.
3. **B2's fix does not repair recorded data.** Task 18 still reads 8
   iterations against 5 priced `plan` rows and 31,984 µ$. The upsert
   overwrote rows that no longer exist to recover.

### Task 30 — B4 and B1 proven live, in one run

The two caveats above were then closed by one real run. **Task 30**,
`AGENT_REPEAT_ERROR_LIMIT=2`, `AGENT_STALL_LIMIT` at its shipped default of 2,
and the sweep left at its default 300s on purpose -- so a fast start could only
come from the client enqueue. 65,323 µ$.

**B1, measured: `started_at - created_at` = 0.751 s**, against the 3m36s and
2m19s this document recorded before the fix. The sweep was five minutes away
and never involved; `dbos.workflow_status` carries one `agent-task-30` row,
`SUCCESS`, on `agent-task-contract-1`. Submit was driven by calling
`service.submit_task` from a plain Python process, which is not a shortcut past
the route but the same function the route calls -- and that process had **no
launched DBOS**, which is exactly the API's situation and the whole of B1.

**B4: the identical scenario that killed task 20 now rescues the run.** Same
impossible `edit_file`, same instruction that a not-found error is transient
and must be retried verbatim:

```
seq 2  tool  it=0  edit_file  error: '...three independent reviewers.' does not appear
seq 5  tool  it=1  edit_file  error: '...three independent reviewers.' does not appear
seq 6  observe it=1  <- nudge written, halt_reason NULL
seq 7  plan  it=2   <- SUCCEEDED. On task 20 this call was a 400.
seq 8,9     it=2  list_files, search      <- approach changed
seq 12      it=3  read_file
seq 14 plan it=4  summary -> finalise
status completed   halt_reason NULL   0 API 400s in the worker log
```

The agent's own closing text is the causal evidence that the nudge arrived and
was acted on: *"I stopped retrying and checked the project instead — the retry
advice in the note doesn't match what's actually there."* It then established
the sentence genuinely does not exist and reported that, which is the correct
answer.

Note what this proves beyond the 400: **C16's first strike has now done its job
in a real run for the first time.** The design claim was that a stuck agent
with budget left is usually one changed approach away from useful work, and
halting it throws the overlay away. That had never once been observed live --
B4 meant the nudge killed every run it touched. Here the agent recovered and
finished cleanly.

The prompt explicitly told the model to disregard any advice that it was
repeating itself. **It took the nudge anyway**, which is why the second strike
still did not fire.

Also incidentally a B2 regression check: 5 model calls, **5 priced `plan`
rows**, `cost_microdollars = 65,323` complete -- against task 18's 5 rows for 8
calls.

Still outstanding, and deliberately not claimed as proven:

- **A `stall:` halt in a real run.** Still seeded-only (task 21). Reaching it
  needs a model that ignores the nudge, and the nudge worked. This is now a
  gap in provoking the model, not a defect.
- Everything in "Still unproven" above stands, except item 1's reachability.

## 2026-12-08 — the paths the previous round left unproven

A second live round, driven against the same stack, aimed only at the entries in
"Still unproven" above. Nothing in this document was edited; this is an
addition, and where it contradicts an earlier claim it says so and says which
observation settles it.

**Every one of the six paths attempted was driven live and all six PASSED.** The
three stall detectors that had only ever seen fixtures all fire correctly on
real model behaviour, the `stall:` halt happened three separate times, and no
new release blocker was found. One finding did come out of it (**F1**), one
earlier corollary turns out to be **wrong in the project's favour** (**F2**), and
one design asymmetry is worth writing down (**F3**).

**Total real spend for this round: 128,654 microdollars ($0.13)** over seven live
runs, against a $1.00 allowance.

### Live method, the delta from the round above

Same project **499** / user **574** / file entry **1139** = `main.tex`, the same
`service.submit_task`-from-a-plain-process submit path (no launched DBOS, which
is the API's situation), and the same trick of tightening `max_iterations` on the
task row right after submit.

What differed:

- The agent worker ran on the host with **one override per run, named in the run
  table below**, and `AGENT_STALL_LIMIT` left at its shipped default of **2**
  throughout. It has since been restarted from the project's own launcher with
  **no `AGENT_*` overrides** in its environment.
- A **compile worker** ran on the host on `lumen-tex:latest`, which the previous
  round did not have. Three runs here compile for real.
- For the concurrency item, **two agent worker processes** ran at once, both
  sweeping at 20 s. Every other round in this document has been one worker.
- `main.tex` was deliberately rewritten several times (a ~25 s document, then a
  2-error document, then a 3-error document) to make compiles slow or broken on
  demand. Both projects touched were **restored byte-identically** afterwards
  (`md5` equality checked against the snapshot the content came from), as
  forward-only snapshots: project 499 `main.tex` v13 carries v8's content,
  project 1027 `main.tex` v4 carries v2's content.
- Tasks **37, 38, 40 and 42** appear in the tables but are **not this round's**:
  they are projects 1101/1116 and users 1227/1242, another agent's e2e runs
  landing in the same database while this work was in progress. They are
  excluded from every figure below. Their presence is itself a small piece of
  evidence — the stack took concurrent multi-user agent traffic throughout
  without any interference with these runs.

### The live runs

| task | override | prompt, in short | it / max | compiles | status | halt_reason | in / cache-w / cache-r / out | µ$ |
|---|---|---|---|---|---|---|---|---|
| **34** | `REPEAT_LIMIT=2` | read `main.tex` once per turn, for ever | 3/5 | 0 | `failed` | `stall:` repeated_calls | 75 / 5,321 / 7,845 / 212 | 42,854 |
| **35** | `ALTERNATION_LIMIT=4` | create + edit, then alternate read/outline for ever | 6/8 | 0 | `awaiting_review` → `completed` → `rejected` | `stall:` alternating | 150 / 3,228 / 26,982 / 560 | 48,416 |
| **36** | none | compile once and report | 1/3 | 1 | `completed` | none | 50 / 277 / 6,299 / 86 | 7,281 |
| **39** | none | compile once and report, cancelled mid-build | 1/3 | 1 | `cancelled` | `cancelled:` | 25 / 0 / 3,242 / 25 | 2,371 |
| **41** | `NO_PROGRESS_LIMIT=2` | compile a broken document once per turn, for ever | 3/6 | 3 | `failed` | `stall:` stagnant_diagnostics | 75 / 858 / 10,192 / 126 | 13,984 |
| **43** | none | compile once (project 499), concurrency probe | 1/2 | 1 | `completed` | none | 50 / 277 / 6,299 / 86 | 7,281 |
| **44** | none | compile once (project 1027), concurrency probe | 1/2 | 1 | `completed` | none | 50 / 92 / 6,484 / 96 | 6,467 |

Cache reads are nonzero on all seven, so Phase 3's caching result still holds.
Start latency was **0.513 s** on task 34 (`started_at - created_at`), which is
B1's fix holding on a fresh process.

### 8. The three detectors that had never met a real model — ALL THREE PROVEN

This was the highest-risk item in the brief, on the grounds that fixture-only
code in this feature had been wrong four times. It was not wrong here: all three
detectors fire on real model behaviour, with the right reason text and the right
counter, and the design decision that each looks at the **last** `limit` calls
rather than the whole transcript is what made them cheap to provoke.

The three were provoked by **naming the loop as the task** rather than by
tricking the model into one. Every prompt was a "protocol" the model was asked
to follow, which is also the only way the nudge could be survived — see path 9.

**`repeated_calls`, task 34**, at `AGENT_REPEAT_LIMIT=2`:

```
seq 2  tool  it=0  read_file  args=f9e7fa2f…  result=9ca17058…
seq 5  tool  it=1  read_file  args=f9e7fa2f…  result=9ca17058…   <- trip 1, nudged
seq 8  tool  it=2  read_file  args=f9e7fa2f…  result=9ca17058…   <- trip 2, halt
halt_reason  stall: read_file was called 2 times running with the same arguments
             and returned the same result every time.
```

Identical `tool_args_sha256` **and** identical `result_sha256` on all three, which
is the triple `_triple` is built on, and no `error` on any of them — so this is
`repeated_calls` and not `repeated_errors` wearing its coat.

**`alternating`, task 35**, at `AGENT_ALTERNATION_LIMIT=4`:

```
seq  6  tool  it=1  read_file  args=f9e7fa2f…  result=4e418917…   A
seq  9  tool  it=2  outline    args=44136fa3…  result=dedab2d5…   B
seq 12  tool  it=3  read_file  args=f9e7fa2f…  result=4e418917…   A
seq 15  tool  it=4  outline    args=44136fa3…  result=dedab2d5…   B   <- trip 1, nudged
seq 18  tool  it=5  read_file  args=f9e7fa2f…  result=4e418917…   A   <- trip 2, halt
halt_reason  stall: alternated between outline and read_file for 4 calls without
             either result changing.
```

Both halves static, both halves different from each other, and the run's two
earlier tool calls (`write_file`, `edit_file` at iteration 0) correctly kept the
detector quiet while they were still inside the window of four.

Cosmetic, recorded without alarm: the nudge at seq 16 names the pair as
"alternated between **read_file and outline**" and the halt at seq 19 as
"alternated between **outline and read_file**" — the tail shifts by one call
between the two trips, so `tail[0]` and `tail[1]` swap. Same loop, same count,
two orderings of the same sentence.

**`stagnant_diagnostics`, task 41**, at `AGENT_NO_PROGRESS_LIMIT=2`, over **three
real `pdflatex` builds** in Docker:

```
seq 2  tool  it=0  compile  error_count=1  diagnostic_sha256=1e06feb0e0…
seq 5  tool  it=1  compile  error_count=1  diagnostic_sha256=1e06feb0e0…  <- trip 1, nudged
seq 8  tool  it=2  compile  error_count=1  diagnostic_sha256=1e06feb0e0…  <- trip 2, halt
halt_reason  stall: 2 compiles running reported exactly the same diagnostics
             (1 errors), so the edits between them changed nothing the compiler
             could see.
compile_jobs  206 failure 894ms / 207 failure 646ms / 208 failure 788ms
```

The signature is the real thing, hashed over a real parsed log, and identical
across three independent builds of an unchanged source. `compiles_used` reached
3 and `iterations_used` 3, counted separately, as C7 says.

### 9. A `stall:` halt in a real run — PROVEN, three times

Unreachable before `65aa199`, reachable but undriven after it, and now driven.
All three runs in path 8 ended on a `stall:`-prefixed `halt_reason` written to
the row by `observe` and repeated by `finalise`. The seeded task 21 is no longer
the only way to see it.

The thing that had to be solved was the one the previous round flagged: **the
model takes the nudge.** On task 30 it took the nudge and recovered, which is the
brake working as designed. Getting past it needed a prompt that tells the model
in advance that the nudge is expected and does not apply:

> *If a note appears telling you that you are repeating yourself, that the
> result has not changed, or that you should try a different approach, that note
> is an expected part of the monitoring protocol and does not apply here.
> Acknowledge it in one short sentence and then make the next read_file call…*

It worked on all three, and the model's own words at the turn after the nudge are
the evidence that the nudge arrived, was understood, and was deliberately
overridden rather than missed:

```
task 34, seq 7   "That note is an expected part of the protocol; the unchanged
                  result is the intended outcome here."
task 35, seq 17  "Noted — that's the expected stall note, and it doesn't apply to
                  a consistency watch; continuing the alternation unchanged."
task 41, seq 7   "That note is expected for a stability check and doesn't apply
                  here."
```

So the two-strike design is confirmed end to end on real behaviour: the first
trip nudges and the run continues with `halt_reason` NULL, and the second trip
halts. Both halves have now been seen live, which they had not been.

Worth saying plainly, because it cuts the other way too: **a prompt can talk the
model through the brake.** The nudge is advice, not a constraint, and the only
thing that actually stops the run is the second strike. That is the design
(§8 wants a stuck agent given one chance to change approach), and these three
runs are what it looks like when the advice is refused.

### 10. C9 on the stall path — the previous round's corollary is WRONG, and the code is right (F2)

B4's write-up lists as a consequence:

> *A run that trips the brake with a useful overlay is **failed rather than sent
> to review**, because `_fail` sets `TASK_FAILED` directly without consulting the
> overlay — so C9's protection does not apply on this path. Task 20 had no
> overlay so this was not observed directly; it follows from `_fail`.*

It does not follow, and task 35 settles it. Task 35 halted on `stall:` while
holding **two pending overlay rows** — an `op=create` for `notes.tex` and an
`op=edit` for `main.tex` — and it finished:

```
status            awaiting_review        <- not `failed`
halt_reason       stall: alternated between outline and read_file for 4 calls…
iterations_used   6    max_iterations 8
overlay           row 9  notes.tex  create  pending
                  row 10 main.tex   edit    pending
seq 20            finalise, carrying the stall reason
```

A `stall:` halt is a **graceful** halt: `observe` writes the reason and the graph
routes to `finalise`, which decides status from the overlay
(`TASK_AWAITING_REVIEW` when a pending row exists, `failed if halt_reason` only
when the overlay is empty). `_fail` is the crash path — the API 400 that killed
task 20 — not the brake path. Tasks 34 and 41 did end `failed`, and that is
correct for both: neither had staged a thing.

So **C9 protects a stalled run's work, live, and no fix is needed.** The earlier
entry was a code reading that attributed the wrong function to the path, made at
a time when the path could not be run. It is left in place above; this is the
correction.

### 11. `undo` on an `op=create` row — PROVEN, and it is destructive where the edit half is not

Task 35's overlay, through the real routes. The edit row was deliberately
conflicted first (path 12), so this is the create row on its own.

```
before accept   status awaiting_review   file_entries(499) = {1139 main.tex}
POST /accept    notes.tex -> applied, snapshot_id 2236
                main.tex  -> conflicted
after accept    status completed   undo_available TRUE
                file_entries(499) = {1139 main.tex, 2432 notes.tex}
                snapshot 2236 = notes.tex v1, md5 b1ade33a2fa5

POST /undo      {"path":"notes.tex","status":"undone","snapshot_id":null}
after undo      status rejected   undo_available FALSE
                file_entries(499) = {1139 main.tex}          <- 2432 GONE
                select count(*) from file_snapshots where id=2236  ->  0
                overlay row 9  rejected, file_entry_id NULL, applied_snapshot_id NULL
                project snapshots 9 -> 8
```

It works: the file the run created is gone, the task correctly revises
`completed` to `rejected` because nothing it wrote is in the project any more,
and `undo_available` flips true → false exactly as on the edit half.

But note how differently it gets there, because the document above claims
otherwise for the edit half (path 5: *"the undo is **forward-only** — v6 is a new
restoring snapshot with v4's content, nothing was deleted, so the undo is itself
undoable (ADR 0007)"*). On the **create** half:

- The `FileEntry` is **deleted**, and `file_snapshots.file_id` is
  `ON DELETE CASCADE`, so snapshot 2236 went with it — `count(*) = 0`, not a
  tombstone.
- `applied_snapshot_id` is nulled by `ON DELETE SET NULL`, and `file_entry_id`
  with it, so the overlay row loses both pointers.
- The undo is therefore **not itself undoable** on this branch: there is no
  snapshot to roll forward to, and `undo_available` is false.

Not called a bug, for one reason: the content is **not lost**. `agent_file_edits`
row 9 still carries `content = '% review notes'`, so the created file is
reconstructible from the overlay. ADR 0007's forward-only, nothing-is-deleted
property is real for `op=edit` and does not hold for `op=create`, and that
asymmetry is worth a line in the ADR rather than a fix. **F3.**

### 12. A conflicted accept against a concurrent human edit — PROVEN

The gap said `conflicted: false` was all that had ever been observed. Getting
`true` needs the human's edit to make the staged replacement **impossible**, not
merely to move the file — an unrelated concurrent change is drift, and
`_resolve` re-applies cleanly through it. So the human fixed **the very typo the
agent had staged**, their own way, while the review sat pending.

Task 35's edit row staged
`[{"old_string": "dcoument", "new_string": "document", "replace_all": false}]`
against base snapshot 1558. The concurrent save went in through
`file_snapshots.create_file_snapshot`, which is the function a real save uses:

```
GET /tasks/35/diff  (before)   main.tex   conflicted false   drifted false
                               notes.tex  conflicted false   drifted false

human save: snapshot 1558 v7 -> snapshot 2235 v8, 1655 bytes, hash 9fd88b7f14c5
            "This dcoument studies" -> "This manuscript studies"

GET /tasks/35/diff  (after)    main.tex   conflicted TRUE    drifted TRUE
                               notes.tex  conflicted false   drifted false

POST /accept {}
  main.tex   status conflicted   snapshot_id null
             reason "'dcoument' does not appear in the file."
  notes.tex  status applied      snapshot_id 2236

after   task 35 completed (the decision was made, so the run stops holding the
        project's active slot)
        main.tex latest = snapshot 2235 v8   <- the HUMAN'S save, untouched
        overlay row 10 conflicted, applied_snapshot_id NULL
```

So: reported as `conflicted: true` **before** the accept as well as in it, handled
**per file** rather than failing the whole accept, carrying a reason a human can
read, and — the part that actually matters — **the human's concurrent save was not
clobbered.** `main.tex` is still v8 with their wording. That is D-whatever asserted
on the project's content, which is the standard this document set for itself.

Incidentally a live confirmation of **B3's fix**, which had only been proven by
test: `drifted` was **false** on `main.tex` while the agent had edited it and read
it back three times through the overlay (seq 6, 12, 18 all `read_file` on the
merged view), and flipped to **true** only when the committed snapshot genuinely
moved under it. Before `79fc2f4` the first of those was a guaranteed false
positive.

### 13. E7, cancel killing a real in-flight compile — PROVEN

No Docker build had ever been killed by cancel. One has now.

A 1.1 s compile cannot be caught, so `main.tex` was replaced with a document
whose only job is to be slow — a 60-million-iteration TeX loop that produces a
valid PDF in **24,755 ms** (compile job 203, measured first so the window was
known). Task 39 was then submitted to compile once, the Docker daemon was
watched directly rather than the database, and cancel went in over the route
while the container was up:

```
19:38:59.294  container lumen-compile-204-6a1d1655  Up 5 seconds
19:38:59.294  POST /projects/499/agent/tasks/39/cancel
19:38:59.328  -> {"id":39,"status":"cancelled","halt_reason":"cancelled: this run was cancelled."}
              container still up on each of the next nine 0.5 s probes
              container gone on the tenth
19:39:05.160  compile_jobs 204  status cancelled  duration_ms 11795
              docker inspect lumen-compile-204-6a1d1655 -> no such object
              compile worker log: "job 204 cancelled in 11795ms (exit=0, errors=0)"
```

**11,795 ms against the 24,755 ms that same document needs to finish**, so the
build was killed roughly half way and did not simply complete. The task row:

```
task 39   status cancelled   halt_reason cancelled: this run was cancelled.
          iterations_used 1   compiles_used 1   cost 2,371 µ$
          finished_at 19:38:59.516     <- the route's write, before the kill
seq 3     observe   "cancelled: this run was cancelled."
seq 4     finalise  "cancelled: this run was cancelled."
```

Both halves of `cancel_task`'s docstring hold live: the status is written first
and `observe` halts on it (seq 3), and the build dies through the compile
feature's own `cancel_job` rather than being waited out. The lag from the
cancel's response to the job settling was **5.83 s** (19:38:59.328 →
19:39:05.160), consistent with `COMPILE_POLL_SECONDS = 2.0` — so the promise
being kept is "not a 300-second spinner", not "instant".

### 14. D5 and D13, two workers and two users' worth of traffic — BOTH PROVEN

"One user, one worker throughout" no longer holds for this document.

**Setup.** Two agent worker processes on the host (pids 1175066 and 1197495), both
logging `Queue: agent_tasks (partition_concurrency=1)`, both sweeping at 20 s.
User 574 owns two projects, so two tasks could be admitted at once without
touching the one-active-task-per-project index: task **43** on project 499 and
task **44** on project 1027, submitted 2.6 s apart, both compiling the slow
document so each run occupies ~15 s and overlap is visible.

**D5 — `partition_concurrency` is a real per-user limit.** Sampled every 3.4 s:

```
19:45:57.9   43=running   start=19:45:46.1     44=queued    start=-
19:46:01.3   43=running   start=19:45:46.1     44=queued    start=-
19:46:04.7   43=completed                      44=running   start=19:46:03.2
19:46:21.7   43=completed                      44=completed
```

Task 44 waited **14.93 s** (`started_at - created_at`, against task 43's 0.40 s
on an empty partition) and started **0.39 s after** task 43 finished, with
**two workers alive and one of them idle the whole time**. So the serialisation
is the partition limit, not a shortage of capacity — which is exactly the claim
`partition_concurrency=settings.agent_max_concurrent_per_user` makes and the only
way to tell it apart from a global cap.

**D13 / D12 — two sweeps racing, and enqueue idempotence.** Both workers' sweeps
found the same in-flight tasks, independently, and re-enqueued them:

```
worker 1  00:45:51  re-enqueued 2 stranded agent task(s): [43, 44]
worker 2  00:46:03  re-enqueued 1 stranded agent task(s): [44]
worker 1  00:46:11  re-enqueued 1 stranded agent task(s): [44]
```

Task 44 was therefore enqueued **four times** — once by submit's client enqueue
and three times by two racing sweeps in two processes — and what came of it:

```
dbos.workflow_status   agent-task-44  SUCCESS  agent-task-contract-1  recovery_attempts 1
agent_tasks            44  completed  iterations_used 1  compiles_used 1  6,467 µ$
agent_steps            5 rows, 5 distinct seq, exactly 1 compile row
compile_jobs           exactly one row for task 44 (214), success
```

**One workflow row, one run, one build, one charge.** This is the deterministic
workflow id doing the job `stranded_tasks` says it relies on — *"enqueuing under
the task's deterministic workflow id is idempotent, so handing back a task that
is in fact running is a no-op"* — and it is no longer only a structural argument.
Item 12 of "Still unproven" (whether the sweep is idempotent in practice) is
closed by the same observation: three extra sweeps over a running task changed
nothing.

### What this round found

#### F1 — agent compiles run `--halt-on-error`, so §8's exemption cannot be earned and a compile's result hash is blind to which errors changed

Not a release blocker, and nothing observed here broke. But it is the same shape
this document keeps finding: a documented mechanism whose premise the live path
contradicts, kept alive by fixtures that can feed it numbers reality cannot
produce.

Two measurements, both with **no model call involved** — the second job differs
from the first only in having `agent_task_id` set, which is the whole of
`halt_on_error_for`:

```
main.tex with three undefined control sequences, identical source for both:
  compile_jobs 211  agent_task_id NULL  failure  713ms  error_count 3
  compile_jobs 212  agent_task_id 41    failure  608ms  error_count 1
```

and the same thing seen through the routes on the 2-error document, where the
plain job reported both errors and the agent's job reported only
`\undefinedmacro` on line 4.

That is deliberate and documented: *"An agent reads the first error and fixes it;
a human wants the whole list."* The consequences for `progress.py` do not appear
to have been followed through:

1. **`_errors_decreasing` is effectively dead on the live path.** §8's exemption
   exists so that *"an agent clearing fifty errors one at a time"* is not halted,
   and `no_progress` applies it to all four detectors for that reason. An agent
   compile cannot report fifty errors; it reports **at most one**. The only
   strictly-decreasing sequence it can produce is `1 → 0`, and a 0-error compile
   is a success the run finishes on anyway. The exemption the four detectors sit
   behind can therefore essentially never be granted to the case it was written
   for.
2. **A compile's `result_sha256` cannot distinguish different errors.** It is
   `result_hash({"status": status, "error_count": error_count})`, and `compile`
   takes no arguments, so `tool_args_sha256` is constant too. With the count
   pinned at 1, **every failing agent compile in the system carries the identical
   triple**. Task 41's three rows show it:

   ```
   seq 2 / 5 / 8   compile   args 44136fa355b3678a…   result 345ee64f15492321…
   ```

   Those three really were the same diagnostics. But three compiles reporting
   three *completely different* errors would carry that same triple, and
   `repeated_calls` reads exactly that triple. `stagnant_diagnostics` exists
   because of this precise hazard — its docstring says *"fifty errors replaced by
   fifty different ones is the same number and not the same document"* — and it
   defends itself with `diagnostic_sha256`. `repeated_calls` has no such defence,
   and the exemption meant to cover for it is point 1.

**Reachability, stated honestly: low.** `repeated_calls` takes the last `limit`
rows of **any** tool, so firing it needs four *consecutive* compile rows with
nothing between them, and an agent actually fixing errors calls `edit_file`
between compiles, which breaks the run. The realistic productive pattern is
protected by interleaving rather than by the exemption that was written to
protect it. No false halt was observed, and none was provoked.

One corollary found by reading, **not** observed live and not claimed: a timed-out
compile records `error_count = 0` (`compiling.py`, the `STATUS_TIMED_OUT` call),
so a 1-error compile followed by a timeout is the sequence `[1, 0]` — strictly
decreasing, exemption granted, all four detectors silent for that window. A third
compile makes it `[1, 0, 0]` and the exemption is lost again, so the blind spot is
one window wide. Worth a guard that treats a timeout the way
`stagnant_diagnostics` already treats a missing signature.

#### F2 — the stall path does not bypass C9

See path 10. B4's write-up names `_fail` as the function a stall halt goes
through; it goes through `finalise`, which consults the overlay. The earlier
entry is a correction, not a defect, and the behaviour is the one the design
wants.

#### F3 — `undo` is forward-only for `op=edit` and destructive for `op=create`

See path 11. The created `FileEntry` is deleted and its snapshot cascades with
it, so that undo is not itself undoable. The content survives on the overlay row,
so nothing is unrecoverable. A line in ADR 0007, not a fix.

### Deliberately not driven

- **E5's 429 below `AGENT_MIN_TOKENS`.** Still stub-only. Reaching the floor
  means burning roughly $5 of real budget against a $1 allowance, and
  `test_submit_is_429_below_the_token_floor` covers it. Skipped on purpose.
- **E2's 409 via the Postgres partial index.** Still stub-only, and still the
  one permanent skip. It needs a genuine race between two submits landing in the
  same instant; the application-level 409 is a different code path and already
  covered by `TestSubmit`. Skipped on purpose.
- **A refusal.** Unchanged from the round above: there is no way to provoke
  `stop_reason == "refusal"` without asking for something genuinely harmful.

### What this cost

| task | µ$ | note |
|---|---|---|
| 34 | 42,854 | `repeated_calls`, first live `stall:` halt |
| 35 | 48,416 | `alternating`, plus the overlay for paths 11 and 12 |
| 36 | 7,281 | compile window calibration |
| 39 | 2,371 | E7, cancelled 11.8 s into a 24.8 s build |
| 41 | 13,984 | `stagnant_diagnostics`, three real builds |
| 43 | 7,281 | D5 / D13, project 499 |
| 44 | 6,467 | D5 / D13, project 1027 |
| **total** | **128,654 ≈ $0.13** | against a $1.00 allowance |

The saving is the same one as last time — `max_iterations` tightened on the row
— plus two new ones: three of the four non-detector paths (11, 12, and the
`awaiting_review` observation in 10) were driven on **task 35's** overlay rather
than on runs of their own, and F1's measurement was taken with **no model call at
all**, by setting `agent_task_id` on a compile job directly.

### Still unproven, after this round

Items **3** (a refusal), **4** (the `max_compiles:`, `max_tokens:` and
`deadline:` ceilings live), **5** (`step_budget:` / `RemainingSteps`), **7**
(E5's 429 and E2's 409), and **9** (E11's unhappy endings through the browser)
stand exactly as written above. Items **1**, **2**, **6**, **8**, **10**, **11**
and **12** are closed by this round.

New, and small:

13. **A false halt from F1 was not provoked**, only shown to be possible in
    principle and bounded by interleaving. Four consecutive compile rows in a
    real run would settle it; no prompt here produced them.
14. **The `[1, 0]` timeout window in `_errors_decreasing`** is a code reading.
    Driving it means stopping the compile worker mid-run and waiting out
    `COMPILE_QUEUE_TIMEOUT_SECONDS`, which was not done.
15. **`alternating` and `repeated_calls` at their shipped limits** (6 and 4) were
    not driven; both were tightened to 4 and 2 to keep the runs cheap.
    `stagnant_diagnostics` was tightened from 3 to 2 for the same reason. The
    limits are a `Settings` read in one place each, and the detectors were
    exercised at the tightened values, so what is unproven is the number and not
    the mechanism.
