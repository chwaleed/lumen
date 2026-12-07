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
