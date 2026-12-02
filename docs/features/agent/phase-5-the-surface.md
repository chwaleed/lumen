# Agent Phase 5 — The Surface: Implementation Plan

**Goal:** Make the agent reachable. Nine routes, the spend cap that makes the per-run
ceilings mean something, and the panel a user actually drives it from.

**Architecture:** Thin routers over `src/agent/service.py`, per `CLAUDE.md`. Phase 1's
`accept_task`/`reject_task`/`undo_task`/`undo_available` and Phase 4's `enqueue_task` already
exist — the service layer composes them, it does not reimplement them. The frontend
**polls**, exactly as `use-compile-hook.ts` already does.

**Not in this phase, and the spec is explicit:** streaming. §11 — *"The frontend polls, as
it already does for compiles. Streaming the transcript is a later change at one call site
and buys nothing in v1."*

## Global Constraints

- Every response goes through `ApiResponseBuilder`, so every endpoint returns
  `{success, message, data}`.
- **Another user's project 404s, never 403** — ADR 0003. Every route resolves the project
  through the same ownership check the existing routers use.
- Routers stay thin: validation and DB work live in `service.py`.
- All config through `Settings`. No bare `os.getenv`.
- Frontend: **bun, never npm.** Next.js 16 — read `frontend/node_modules/next/dist/docs/`
  before writing. Colours only from the semantic tokens in `globals.css` — never raw
  Tailwind palette values. Filenames lowercase kebab-case. Page state in
  `app/project/[id]/use-<name>-hook.ts`. Server calls via `lib/http/client.ts` on relative
  paths; the browser never talks to port 9000.
- No migration. Every column already exists.
- Commit: imperative subject under ~72 chars, body explains WHY. **Never a
  `Co-Authored-By` trailer, a "Generated with Claude Code" line, or any AI attribution.**

---

## The API contract

Frozen here so the backend and the panel can be built in parallel. All paths under
`/projects/{project_id}`, all wrapped in `{success, message, data}`.

```
POST   /agent/tasks              {prompt, mode} -> task        201; 409 if one is active;
                                                                429 if over budget
GET    /agent/tasks                             -> [task]      newest first
GET    /agent/tasks/{id}                        -> task
GET    /agent/tasks/{id}/steps   ?limit&offset   -> {steps, total}
GET    /agent/tasks/{id}/diff                   -> {files: [file_diff]}
POST   /agent/tasks/{id}/accept  {paths?}       -> [applied]   default: every pending path
POST   /agent/tasks/{id}/reject  {paths?}       -> [applied]
POST   /agent/tasks/{id}/cancel                 -> task
POST   /agent/tasks/{id}/undo                   -> [applied]
```

`task`:

```json
{"id": 1, "status": "awaiting_review", "mode": "review", "prompt": "...",
 "iterations_used": 3, "max_iterations": 25,
 "compiles_used": 0, "max_compiles": 20,
 "tokens_used": 12457, "max_tokens": 2000000,
 "cost_microdollars": 18811, "halt_reason": null, "summary": "...",
 "review_expires_at": "2026-12-04T17:38:16Z", "undo_available": false,
 "created_at": "...", "started_at": "...", "finished_at": "..."}
```

`step` — one transcript row, the shape the live list renders:

```json
{"seq": 4, "node": "plan", "iteration": 1, "tool_name": null,
 "message": "Reading the file first.", "error": null,
 "duration_ms": 2140, "cost_microdollars": 4200, "created_at": "..."}
```

`tool_input` and `tool_output` are **deliberately not in `step`**. They hold truncated
file bodies, the sweep nulls them after retention anyway, and the panel renders a
one-line summary — shipping them would put a thesis chapter in every poll response.

`file_diff`:

```json
{"path": "chapters/intro.tex", "op": "edit", "status": "pending",
 "preview_content": "...", "conflicted": false, "drifted": false}
```

`conflicted` is a row whose base moved (accept would refuse it); `drifted` is read-set
drift — **a warning, not a blocker**, per §13.

---

## Acceptance Tests

**E1. Submit returns the task and enqueues it.** 201, status `queued`, ceilings
snapshotted onto the row.

**E2. A second submit while one is active returns 409.** `awaiting_review` counts as
active — that is the whole point of the partial unique index.

**E3. Another user's project 404s on every one of the nine routes.** Parametrised over
all nine. ADR 0003, and the one test that must not be written per-route by hand.

**E4. The spend cap clamps `max_tokens` at submit.**
Given a user who has spent most of `AGENT_USER_COST_CAP_MICRODOLLARS` over the rolling
24h; then the new task's `max_tokens` is `min(AGENT_MAX_TOKENS, affordable)` where
`affordable = remaining // round(AGENT_OUTPUT_COST_PER_MTOK)`.

**This is the test that makes the cap real rather than advisory.** Without the clamp, one
run can overshoot a $5 cap to $18, which is not a cap. Priced at the **output** rate
throughout — the conservative direction, since a run billed partly at input and
cache-read rates can only under-spend.

**E5. Submit returns 429 below `AGENT_MIN_TOKENS`.** A quota, not a validation error, and
not a run that can afford four tokens.

**E6. The window is rolling 24h, summed over the user's tasks.** A task from 25 hours ago
does not count against the budget; one from 23 hours ago does. **Per user, not per
project** — per-project is the boundary the attack walks around.

**E7. Cancel also cancels an in-flight compile.** Through the existing `cancel_job`, or a
user who cancels waits out a 300-second build watching a spinner.

**E8. Accept, reject and undo are the Phase 1 functions.** Asserted by behaviour, not by
mocking: accept applies and the snapshot changes; reject leaves the project untouched;
undo restores. The routes add auth, serialisation and 404s — nothing else.

**E9. `steps` omits `tool_input`/`tool_output`.** The payload guard, asserted on the
response body.

**E10. The diff reports conflicted and drifted per file.** A conflicted row is flagged
rather than hidden, and drift is a warning the panel shows without blocking accept.

**E11. The panel drives a run end to end.** Prompt and mode in; the step list grows while
running; totals update; cancel works; on `awaiting_review` a per-file diff with accept and
reject per file and accept-all as the default; undo offered while valid.

**E12. Suites green.** Backend default run; `bun run test:unit`; `bun run test:e2e:local`.

---

## Tasks

| # | Task | Tests | Owns |
|---|---|---|---|
| 1 | Backend: budget, service, schemas, router | E1–E10 | `src/agent/{budget,service,schemas,router}.py`, `src/main.py` (mount) |
| 2 | Frontend: the agent panel | E11 | `app/project/[id]/components/agent-panel/`, `use-agent-hook.ts` |

Both run in parallel against the contract above. Task 2 writes its own fixtures/mocks for
the API rather than waiting on Task 1 — the contract is the agreement, and E11's
`@backend`-tagged e2e is what proves the two halves meet.

**The seam, and who owns it:** Task 2 owns the first real call against Task 1's routes.
Phase 3 shipped four things wired to nothing because no task owned a seam; Phase 4 fixed
that with a presence assertion. Here the equivalent is E11's e2e run against a live
backend — if it is skipped, the phase is not done.
