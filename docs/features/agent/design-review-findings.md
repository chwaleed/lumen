# Module 5 review findings

Worklist from the security and best-practices review of
`2026-11-29-automated-agent-design.md`, merged with four rounds of external
research (LangGraph durability, coding-agent security, edit-staging patterns,
tool-interface design).

Severity: **P0** exploitable or broken today · **P1** must change before the
feature ships · **P2** should change, not blocking.

Items marked *verified* were confirmed against this repository's code, not
inferred from the spec.

## Status

**Group A: done**, except A6. Each fix was reproduced as a failure first and
re-run after, rather than reasoned about:

| | Evidence |
|---|---|
| A1 | A project `.latexmkrc` wrote `/compile/PWNED-BY-LATEXMKRC.txt` with the log reading `Rc files read (in order): ./.latexmkrc`. After `-norc`: rc list empty, nothing written, `main.pdf` byte-identical at 11169 bytes. Regression test in `verify.sh` fails if `-norc` is removed. |
| A2 | 24 unit + 5 API tests. `safe_component` and file-entry creation both refuse the name; `latexmkrc.tex` still allowed. |
| A3 | Two sessions produced versions `[1, 2, 2]` before, `[1, 2]` after. Migration's repair path verified on **real Postgres 16.16**, not just the SQLite test fallback: `[1,2,2,3] → [1,2,3,4]`, all content kept, duplicate then rejected. |
| A4 | Cache must be writable — luaotfload aborts `no writeable cache path, quiting` under three separate read-only configurations. Cannot be dropped either: lualatex 12.1s cold vs 0.8s seeded. Split per project; seed costs 0.6s and 251 MB once per project. Direct `\openout` into it was already blocked by `openout_any = p`. **This restored conformance with ADR 0008 rather than deciding anything new** — see below. |
| A5 | `LuaTeX 1.24.0 >= 1.17.0`, `TeX Live 2026 >= 2019`. Asserted now because the image is digest-pinned and a bump is a one-line change. |

**A4 correction.** The commit message presents the per-project split as a
judgement call weighed against disk cost. It is not. ADR 0008 already decided
it, in these words: *"Caches must live outside the container, remounted per job
and **keyed per project** — a shared cache would be a cross-tenant channel."*
ADR 0010 then built a performance dependency on that assumption, noting that if
the cache is lost every agent iteration costs 36s instead of 7s.

So A4 was **implementation drift from a documented decision**, which is a
stronger finding than a design improvement and a more useful one: the ADR was
right, the code had quietly stopped matching it, and nothing was checking. No
new ADR is owed. Worth asking what else has drifted — the review found this one
by accident, while looking for something else.

Two extra defects surfaced while verifying A4 and are fixed in the same group:
the cache seed path was hardcoded to a TeX Live release the next upgrade would
have silently broken, and a failed seed was completely silent — compiles keep
working, 15× slower, with nothing saying why.

Suites after Group A: **318 backend tests passed**, **`verify.sh` 15 passed / 0
failed**.

**A6 is deferred to B5, deliberately.** It wants a lease and heartbeat on
`compile_jobs`, but the finding itself says wall-clock staleness is workable
until a minutes-long agent run nests on top of it. Building a lease now means
building one with no consumer and guessing its shape; B5 needs a fencing epoch
and a heartbeat that runs off the blocking thread, and the two should be
designed together.

**Group B: done.** All eight applied to the design spec. Two of them collapsed
into one mechanism, which is the main thing the pass bought: because B8's
`edit_file` stores string *replacements* rather than resulting content, B1's
conflict policy becomes "re-apply the replacement to current content" — a match
that is still unique is unambiguous by construction. No merge library, no
three-way merge, and a human editing elsewhere in the same file stops being a
conflict at all.

A6 is resolved as part of B5: `compile_jobs` keeps wall-clock staleness and
gains no lease. One liveness lease on the agent run plus one deadline on the
compile is coherent; two nested liveness leases would be two things to get
right.

Two errors in the rewrite, caught in the audit and fixed:

- The spec sent an implementer to `src/shared/project_files.py` for
  `materialise_project`, which actually lives in `src/compiles/service.py`.
  That is build step 1, so it would have been the first thing anyone hit.
  Pinning it down also showed the resolver belongs in one branch only, which
  makes the S3-asset exclusion (C13) fall out for free — a `file_url` entry
  never reaches the resolver and has no snapshot to record as a base.
- §8 still justified reading the step log by claiming the overlay "has already
  forgotten the earlier write", which stopped being true once B8 made `edits`
  append. The real reason is better: the step log also records the edits
  `edit_file` *refused*, and an agent retrying a replacement that matches
  nothing is looping just as surely as one reapplying the same change.

**Group B incidentally closed 16 of the C/D items**, because they lived in the
sections being rewritten: C2, C3, C4, C5, C7, C9, C10 (the full-dedup-set half),
C11, C12, C15, C16, C17, C20, D1, D2, D3, D4.

**Group C: done.** The remaining eight applied to the design spec. Decisions
worth recording, because several were open questions rather than mechanical
edits:

| | Decision |
|---|---|
| C1 | Concurrency enforced **at claim** (queued, not rejected — the existing compile pattern); spend enforced **at submit** with a rolling 24h cap. Critically, each run's snapshotted `max_tokens` is **clamped to the remaining budget**, priced at the output rate. Without the clamp a $5 cap admits an $18 run and is not a cap. |
| C6 | Keep the lock, add a TTL, **auto-reject** on expiry. Asymmetric on purpose: rejecting discards an overlay and changes nothing, while auto-accepting unreviewed edits is the behaviour nobody asked for. |
| C8 | Agent compiles get their own slot — 2 interactive + 1 agent per user. A deliberate capacity increase from 2 to 3; the alternative is an agent that starves the Compile button while it runs. A queue timeout becomes a retryable tool error, not a run failure. |
| C10b | All four signals keyed on `(tool, args, **result**)`, not arguments alone. Exemption is **strictly decreasing error count** — measurable, rather than the hand-maintained "exempt batch operations" lists other harnesses carry. First stall **re-plans**; only the second halts. |
| C13 | Enforced in a refusal table, including `write_file` over an existing path. Delete/move/rename are enforced *by absence of a tool*. |
| C14 | Payload **redaction**, not row deletion: bodies nulled, row kept with tokens, cost and timing. The audit and cost trail survive; the bulk does not. |
| C18 | Over-ceiling reads are **refused, not truncated** — a silent truncation makes the agent reason about a document whose end it cannot see. Recorded hash is of the whole file even for a partial read. |
| C19 | `search` added as a seventh tool. The cheapest token win on the list. |

C6, C14 and the checkpoint pruning collapsed into one sweeper (§7.1), since all
three exist for the same reason: nothing in this design cleans up after itself.

One contradiction introduced and fixed during the pass: a $5 daily cap beside an
$18 per-run ceiling, which made the cap meaningless on the first run of the day.
The clamp in §6.1 is the fix, and it falls out of the ceilings already being
snapshotted per task. A dimensionally sloppy formula in that same paragraph was
also replaced with one that states the units.

**Nothing from the review is now outstanding.** Group A shipped as code, Groups
B, C and D are in the design spec, and §16 of the spec lists what is
deliberately out of v1 with the reason for each.

## Durability decided: DBOS, not a LangGraph checkpointer (2026-11-29)

E5 is resolved. Deployment is a single server, so the options narrowed to
hand-rolled durability versus a library, and DBOS Transact won on the merits.
Verified against the DBOS docs rather than assumed, because the dependency
interaction was the thing flagged as unverified when the option was first
offered.

**What it deletes from the spec**, which is the case for it:

- `PostgresSaver` entirely — so no second state store, which is the argument
  ADR 0011 already made about the compile queue. C3's quadratic growth (the
  `messages` channel rewritten whole on every step, with file contents in it)
  stops being a problem rather than a managed one.
- The claim loop, `lease_epoch`, `claimed_by`, `lease_expires_at`, the
  off-thread heartbeat and its four rules. DBOS does not need liveness pings to
  know a process died; on a single node it scans for incomplete workflows at
  startup. **This removes the hardest part of the old §7** — a heartbeat that
  had to run off the thread blocked by a 420-second compile.
- C1's per-user concurrency filter in the claim query, replaced by
  `partition_concurrency` partitioned on `user_id`.
- Checkpoint pruning from the sweeper.

**Two real costs, both now written into the spec:**

1. **The migration race is documented and must be handled.** `DBOS.launch()`
   migrates its own system schema and races `migrations/env.py` — the same class
   of problem `checkpointer.setup()` had, and the reason C2 existed. The fix is
   to call `DBOS.migrate(system_database_url=..., schema="dbos")` from
   `migrations/env.py` before Alembic's own revisions, serialised with a Postgres
   advisory lock. Upstream has an open issue asking for this to be cleaner. The
   mitigating detail is that DBOS keeps its tables in a separate `dbos` schema
   rather than in `public`.
2. **DBOS only recovers workflows whose `application_version` matches the
   running process.** On DBOS Cloud old instances are kept alive to drain. On
   one self-hosted server there is nothing to drain to, so a deploy during an
   in-flight run orphans it — and orphaned means `running` forever with nobody
   coming, which looks healthy. For this project, deploying mid-run is routine.
   So `application_version` is **pinned to a workflow-contract version**, bumped
   only when the step sequence changes, `agent_tasks` records the version a run
   started under, and the sweeper fails mismatches loudly. A third-party
   `dbos-monitor` project exists to hunt these orphans, which is fair evidence
   it is a real rough edge.

**One blocking spike before build step 6**, now recorded in §16: whether
LangGraph's executor fast-forwards correctly under DBOS replay with each node as
a step. It should — LangGraph nodes return state deltas rather than mutating
shared state, which is what makes replay reconstructable, and it is the shape
Temporal's own LangGraph plugin uses. But it needs proving, and the fallback (a
plain `while` loop in the workflow, LangChain still supplying the provider
abstraction) would need a one-paragraph amendment to `ch_1_introduction.tex`.
Steps 1–5 are unaffected either way.

---

## A. Pre-existing defects in the current codebase

These are live now and worth fixing whether or not Module 5 ships. The agent
only widens their reach.

**A1 — `latexmk` runs with no `-norc`, so a project file can execute Perl. P0.** *verified*
`compile/compile.sh` builds `latexmk -pdf -interaction=nonstopmode
-file-line-error -synctex=1 … main.tex`. latexmk reads `latexmkrc` and
`.latexmkrc` from the working directory and interprets them as **arbitrary
Perl**, which bypasses ADR 0009's shell-escape allowlist entirely. No agent, no
`\write18`, no prompt injection needed: create the file, click Compile.
Reported against Overleaf (`overleaf#346`) and shipped as a bug by other LaTeX
IDEs (`LaTeX-IDE#111`).
Fix: pass `-norc` unconditionally, then `-r` for rc files we control.

**A2 — no filename validation beyond traversal. P0.** *verified*
`clean_name` (`src/shared/project_access.py:13`) only strips whitespace and
rejects empty. `safe_component` (`src/shared/project_files.py:34`) uses
`(^$|^\.{1,2}$|[/\\\x00])`, which stops traversal but passes `.latexmkrc`
straight through.
Fix: denylist `latexmkrc`, `.latexmkrc`, `texmf.cnf` at creation. The same
denylist closes the agent-config-self-modification class that produced
`CVE-2025-53773` (Copilot edited workspace settings to disable approvals) and
CurXecute (`CVE-2025-54135`).

**A3 — `file_snapshots` has no uniqueness constraint. P1.** *verified*
`__table_args__ = (Index("idx_file_snapshots_file_id", "file_id"),)` — no
`UNIQUE (file_id, version)` — and `create_file_snapshot` does
read-latest-then-increment in Python. Two concurrent writers insert duplicate
versions. The `base_version` 409 in the Monaco save path is good but has no
constraint behind it, so it is best-effort.
Fix: `UNIQUE (file_id, version)` and let the insert conflict be the concurrency
control. This is also what makes the agent's accept guard (B1) unforgeable
rather than advisory.

**A4 — the TeX cache is one shared writable directory across every tenant. P1.** *verified*
`compile.sh` mounts `-v "$CACHE:/texcache"` from the single
`Settings.compile_cache_dir`, writable by necessity (`latexminted` writes cache
files; LuaLaTeX fails fatally if `TEXMFVAR` is read-only). One hostile document
can write what every later compile of every user reads. Published guidance is
explicit: no shared caches between documents or tenants, destroy between jobs
rather than reset.
Fix: per-project or per-job cache, or accept and document the risk.

**A5 — engine version floor is unpinned. P1.**
`CVE-2023-32700`: LuaTeX kept a local `io.popen` reachable via
`debug.getupvalue`, defeating restricted shell escape **completely**; fixed only
in LuaTeX 1.17.0 by moving the control into C. `CVE-2018-17407`: a malicious
Type 1 font achieves RCE in `pdflatex`/`luatex`/`dvips` regardless of
shell-escape settings — and `.pfb` files travel inside thesis projects.
Fix: verify LuaTeX ≥ 1.17.0 and TeX Live ≥ 2018-09-21 in the image, pin the base
image by digest, re-read `shell_escape_commands` on every TeX Live upgrade as
ADR 0009 already instructs.

**A6 — `compile_jobs` has no lease or heartbeat. P2.** *verified*
`reap_stale_jobs` sweeps queued and running rows purely by wall clock, while the
worker blocks in `subprocess.run(timeout=compile_timeout * 3)` = 900s. Workable
alone; it becomes a problem once a minutes-long agent run nests on top of it
(see B5).

---

## B. Architectural changes to the spec

Each of these changes a decision already written down, not just an omission.

**B1 — replace abort-on-mismatch with content-hash plus three-way merge. P1.**
Spec §9 aborts the whole accept on any `base_version` mismatch. The experiment
has been run in public: Claude Code's Edit tool compares mtime before writing,
and `anthropics/claude-code#3513` stayed open from July 2025 to 28 Nov 2026 —
sixteen months. The dominant trigger was **not** concurrent users; it was the
product's own post-write hooks bumping the file between read and write. Failed
files often became *sticky* — unwritable thereafter. The shipped fix **loosened**
the check and told the model what happened.

Lumen has the same self-trigger in git history: `605fcc7` "Save unsaved edits
before compiling" plus `b71e722` "Send the whole buffer when saving". The agent
calls `compile` → pre-compile save fires → version bumps → accept aborts on the
agent's own write. An open tab with autosave does it too.

No shipped product does atomic whole-run accept with abort-on-conflict. The
published alternatives are three-way merge against the read-time base,
notify-and-continue with drift fed back to the model (OpenHands `#18981`
explicitly rejects automatic restoration), or return-the-diff-and-retry. Even
the one paper endorsing a staging layer (arXiv:2509.11826) resolves conflicts as
"human edits win, agent edit queued" — not abort.

Fix: compare content hashes rather than version numbers so no-op saves do not
fire; three-way merge per file against the recorded base; reserve abort for
genuinely conflicting hunks. Lumen has an advantage here that Cursor and Claude
Code lack — `file_snapshots` stores full content per version, so there is a
trustworthy merge base. The spec currently throws it away.

**B2 — define read-set and write-set policies separately. P1.**
Undefined in the spec. If the agent reads `preamble.tex` at v3 and writes only
`chapter2.tex`, does a bump of `preamble.tex` abort? Yes means long runs on an
active project never land; no means accepting edits derived from stale context.
Fix: record both sets per run. Write-set mismatch merges or conflicts; read-set
drift warns in the review UI and feeds the drift diff back into the agent's
context.

**B3 — overlay-aware materialisation, moved to build step 1. P1.**
Filed in the first review as a layering nitpick (C4). That was wrong: it is the
largest functional hole. `materialise_project` builds the work dir from head
snapshots, and the overlay is a database table, not a filesystem. So the agent
either compiles stale project state — it will "fix" errors its own staged edits
already fixed and miss the ones they introduced — or it cannot compile until
after accept, which ships a LaTeX agent that never checks whether the document
builds. Either way the loop loses its only real feedback signal.

Cursor hit this exact wall: their Shadow Workspace is not *runnable* without a
kernel-level proxy folder, which is why it stays hidden-window-only. Replit
concluded git alone was insufficient and put copy-on-write block storage
underneath it.

Fix: make overlay materialisation a parameter of the existing work-dir builder —
`overlay_task_id`, falling back to head snapshot per file. One function, one
extra lookup. It also resolves the import-direction problem via an injected
content resolver. Build step 1, not 3.

**B4 — one side effect per node; split `act`. P1.**
Spec §5 has `act` running several tools in one node. LangGraph re-executes an
incomplete node **from the top**, discarding local variables. `langgraph#9185`
was closed *as not planned* with the maintainer explanation that side effects
need idempotency keys. `#6208` is this exact shape: two tools in one node →
resume → the first runs twice, invisibly, because only the final message lands
in history. `task()` memoization, the one mechanism meant to prevent this, is
itself broken inside subgraphs (`langgraphjs#2667`).
Fix: one side-effecting tool per node; never co-locate an effect with an
interrupt. `write_file`/`edit_file` is an upsert so replay is harmless;
`compile` is not.

**B5 — a lease is not enough; add a fencing token. P1.**
The spec's 120s lease dies during a 420s compile (120s queue + 300s build) —
another worker reclaims the task and two workers run the same run. Four fixes,
and the load-bearing premise is that **eliminating simultaneous attempts is
impossible**, so contain rather than prevent:
- heartbeat from a separate thread or timer, never the thread that blocks
  (heartbeats are throttled server-side, so over-calling is free);
- heartbeat timeout at 2–3× the interval; lease duration tracks liveness, not
  expected job duration;
- **abort the worker immediately when a heartbeat is rejected** — that rejection
  is the signal the lease is gone;
- initial retry interval longer than the heartbeat timeout, so the replacement
  attempt does not start before the evicted one notices.

Plus a **fencing epoch** stamped on every overlay row, with writes and accept
rejecting a stale epoch. Without it, a reaped-but-alive worker keeps writing
overlay rows for a run a second worker is already redoing, and the
`(task_id, path)` key silently interleaves two agents' output into one reviewed
diff.

`langgraph#7417` is this bug class shipped: tool calls over ~180s silently
re-dispatched while still running, caused by a hardcoded non-configurable
`BG_JOB_HEARTBEAT = 120`. Open six months, zero maintainer comments across 83
replies, reporter migrated off.

**B6 — `recursion_limit` is not a loop guard. P1.**
Python LangGraph ≥1.1.4 defaults it to **10,007 super-steps** (JS still 25 —
same graph, 400× different ceiling). `#9163` is an off-by-one where
`GraphRecursionError` fires *after* the graph finished successfully, closed as
not planned. `#9416`: `with_config()` silently ignores an attempt to *lower* the
limit when it equals the env default.
Fix: set it explicitly as a **top-level** config key (under `configurable` it
does nothing), and route to `END` via `langgraph.managed.RemainingSteps` —
`remaining_steps < 2` is what `create_react_agent` uses internally. The
exception is the fuse; the budget in state is the brake.

**B7 — add per-file accept. P1.**
I cut this as YAGNI. Wrong: it is the primary recovery path. Anthropic's own
telemetry (*How we contain Claude*, Mar 2026) found users approved **~93% of
permission prompts**, and "the more approvals a user sees, the less attention
they pay to each"; experienced developers auto-approved about twice as often as
newcomers. arXiv:2610.27801 found approval on superficial inspection, with
oversized diffs among the strongest predictors of shallow review. Anthropic's
response was not better prompts but environmental constraint — an 84% reduction
in prompts.

Structurally: with atomic-only accept, one conflicting file forces
discard-and-rerun, the most expensive recovery in the system. Every tool a human
sits in front of ships per-hunk or per-file (Zed hunks, VS Code
hunks/files/all, Junie per-file revert).
Fix: per-file accept, still one transaction over a subset. Keep atomic-all as
the default button, not the only one.

**B8 — `write_file` becomes `edit_file` (string replacement). P1.**
The spec sends the whole document on every write, and `b71e722` already made
saves whole-buffer, so it compounds. Claude Code's primitive is exact string
replacement with a required prior read and a uniqueness check.
Fix: `(path, old_string, new_string, replace_all?)`, rejecting on zero or
multiple matches. Roughly 30 lines against an append-only snapshot store, and it
buys three things at once: fewer tokens per write, a **content-based** staleness
invariant (which is exactly B1's fix), and a reviewable diff. Keep `write_file`
for new files and genuine whole-document rewrites — the same split Anthropic
uses.

---

## C. Correctness and hardening

**C1 — per-user concurrency and spend caps. P1. Highest ROI item on this list.**
Spec ceilings are all per-task and the lock is per-*project*, so ten projects is
ten concurrent runs. There is no analogue of
`compile_max_concurrent_per_user = 2`. At the spec's own 2M-token default, one
run is roughly $18 on `claude-opus-5`.

Cost grows **roughly quadratically in step count** because each pass resends
accumulated context. There is a catalogue of 63 real budget-overrun incidents
(arXiv:2606.04056), **52 in 2025 alone**. OWASP's 2026 LLM Top 10 moved
Unbounded Consumption up four places to #6. The attack on Lumen needs no auth
bypass: upload a project that always fails with a large log, point the agent at
it, walk away.
Fix: `AGENT_MAX_CONCURRENT_PER_USER`, plus a rolling per-user token/cost budget
checked **in the request path at submit**, not as post-hoc accounting.

**C2 — define the checkpoint tables in Alembic; never call `setup()`. P1.**
`CLAUDE.md` says never create tables directly. `setup()` runs a second,
independent migration system — its own `MIGRATIONS` list tracked in a
`checkpoint_migrations` table, guarded only by an in-process `threading.Lock`,
no Postgres advisory lock. Two replicas cold-starting race it, and Alembic's
history never records the four tables.

**C3 — own checkpoint retention from day one. P1.**
The open-source `PostgresSaver` has no `ttl` parameter and no sweeper; the `ttl`
block in `langgraph.json` is **LangGraph Platform only**. Growth is two-axis:
the `messages` channel is rewritten **whole** on every step that touches it, so
turn *n* stores a blob containing all *n* messages — O(n²) bytes — and this
design puts full file contents in those messages. One production datapoint:
~93 rows across four tables per conversation, 56 MB per 18,000 records.
Fix: `prune(thread_ids, strategy="keep_latest")` and `delete_thread()` on our
own cron; do not give subgraphs their own checkpointer; `DeltaChannel` for
message history; partition by `thread_id` if deletes start locking. Do **not**
build on `ShallowPostgresSaver` (deprecated 2.0.20, removed in 3.0.0).

**C4 — set `durability` deliberately. P2.**
Default is `"async"`, which persists in the background and can lose the newest
checkpoint on a hard crash. `"sync"` where losing the last super-step is
unacceptable, `"exit"` where only the final result matters.

**C5 — make `(task_id, seq)` the idempotency key, explicitly. P1.**
The spec declares the unique index but never says it is the replay guard.
`compile` is not idempotent: a replayed step enqueues a second job.
Fix: counters updated in the same transaction as the step insert; before
compiling, check whether a compile for this `(task_id, iteration)` already
exists. The dedupe record must live **outside** the checkpoint — `#7417` shows
in-checkpoint dedupe fails across worker restarts.

**C6 — `awaiting_review` needs a TTL. P1.**
The partial unique index includes `awaiting_review`, so a user who starts a run,
sees the diff and closes the tab leaves that project unable to run another agent
task forever.

**C7 — specify auto mode's interaction with the staleness guard. P1.**
If auto skips the guard it silently clobbers concurrent human edits,
contradicting §9. If it runs the guard it can fail at the finish line and must
fall back to `awaiting_review`. Pick one and write it down.

**C8 — agent compiles consume the user's compile budget. P2.**
`compile_max_concurrent_per_user = 2`, shared. An agent run starves the user's
own Compile button, and agent compiles can spuriously hit the 120s queue
timeout.
Fix: separate concurrency class for agent compiles, or raise the limit.

**C9 — accept must check `project_max_bytes`. P2.**
`ensure_project_fits` already exists; accept can currently push a project past
its own limit.

**C10 — strengthen no-progress detection. P2.**
Spec halts on three identical ranked top-N diagnostic signatures. Port the
OpenHands `StuckDetector` shape instead: sliding window over the event log,
field-by-field comparison with IDs and metrics stripped, thresholds 4 for
same-action-same-result, 4 for same-action-same-error, **6 for A/B alternation**
(missing entirely from the spec), 3 for consecutive agent messages with no
external input. Two hard-won lessons from its issue tracker: compare **results**
not just arguments (`tolokaforge#1494` — identical args with differing output is
legitimate work), and **exempt** batch/incremental/retry-with-variation phases
or you false-positive on real progress (Gemini CLI).
Also: hash the **full deduplicated** diagnostic set, not the ranked top-N, or
progress below the cut reads as stagnation. And prefer Magentic-One's pattern —
stall counter ≤2 then **re-plan**, not halt — for a stuck agent that still has
budget.

**C11 — undo's validity check is TOCTOU. P2.**
"Still the latest" is checked at render time and acted on later. Re-check inside
the transaction and 409 otherwise.

**C12 — scope `read_log` to `agent_task_id`. P2.**
Otherwise the agent reads a human's compile.

**C13 — tree operations and binary assets need a hard exclusion. P1.**
Delete/move/rename are already non-goals, but `file_entries.file_url` means
**S3-backed assets have no representable base version**, so the overlay cannot
express them at all, and undo-by-new-snapshot cannot un-delete a `file_entries`
row. Claude Code documents this exact hole ("creating, moving, or deleting
directories is not undone by rewinding").
Fix: enforce the exclusion in `edit_file`/`write_file` and say so in the UI
rather than leaving it an omission.

**C14 — transcript retention. P2.**
`agent_steps.tool_input/tool_output` holds truncated file bodies; project delete
cascades handle removal, but nothing prunes old transcripts. Decide a policy and
document it alongside C3.

**C15 — cancel should cancel the in-flight compile. P2.**
Cancel sets the status and `observe` sees it next pass, so a user can wait up to
five minutes. `cancel_job` already exists and can kill the container.

**C16 — write down the prompt-injection posture honestly. P1.**
The spec does not mention injection at all. Two untrusted channels feed the
model: file contents via `read_file`, and the compile log via `read_log`.
`\typeout`, `\message`, `\GenericWarning`, `\PackageError` and
`\immediate\write17` all put attacker text verbatim into `main.log`. There is
published work on exactly this channel (`LogJack`, arXiv:2604.15368).

Cheap and worth doing: deliver file content and log text as a marked,
structurally isolated, non-instruction channel; feed **parsed diagnostics**
rather than raw log text (the spec already does this — keep it); truncate hard;
strip control characters.
Say plainly that none of it is a boundary (see E1), and document that `auto`
mode on a project with imported content is the combination with no defence.

**C17 — state the no-Docker-socket property as a requirement. P2.**
Because the agent enqueues a `compile_jobs` row rather than shelling out, the
agent worker needs no Docker socket — so the process holding the
`ANTHROPIC_API_KEY` is not on the LaTeX container host. The spec gets this right
by accident and never says so, which invites a later "simplification" that calls
`compile.sh` directly. `compile.sh` already carries the matching warning: never
add an env var carrying a credential, because a document can
`\input{/proc/self/environ}` and it lands in the log.

**C18 — `read_file` needs `offset`/`limit`. P2.**
The spec returns whole files. Claude Code's `Read` caps a single call at 25,000
tokens and refuses files over 256 KB precisely so the model pages instead of
inhaling. A thesis chapter is exactly the file where this matters.

**C19 — add a `search` tool. P2.**
Grep over the overlay plus snapshots. Claude Code ships `Glob` and `Grep` as
separate unprivileged tools so "find where this macro is defined" does not cost
twenty `read_file` calls. The spec has no search tool; this is the cheapest win
available.

**C20 — widen path validation. P2.**
The spec rejects `..` and paths outside the project. Also reject absolute paths,
NUL bytes, names colliding with latexmk artifacts and with `MANIFEST_NAME` (used
by `_prune_removed` — an agent writing that filename corrupts the prune logic),
and apply the A2 denylist.

---

## D. Anthropic API correctness

**D1 — four token counters, not two. P1.**
Spec §5 enables compaction, so runs are mostly cached prefix.
`cache_creation_input_tokens` bills at 1.25× (5-minute TTL) or 2× (1-hour), and
`cache_read_input_tokens` at 0.1×. `input_tokens` is the **uncached remainder
only**: total prompt = `input_tokens + cache_creation_input_tokens +
cache_read_input_tokens`. Metering on `input_tokens` alone under-reports a long
run by an order of magnitude, which makes both the cost column and the token
ceiling fiction.

**D2 — the 20-block cache lookback. P1.**
Each `cache_control` breakpoint walks back at most 20 content blocks, max 4 per
request. A turn appending many `tool_use`/`tool_result` pairs — precisely the
compile loop — **silently misses the cache**, with no error.
Fix: an intermediate breakpoint every ~15 blocks, and assert
`cache_read_input_tokens > 0` in the test suite, because every invalidator fails
silently (a timestamp in the system prompt, `json.dumps` without `sort_keys`, a
per-tenant tool list, a mid-run tool change). Minimum cacheable prefix on
`claude-opus-5` is 512 tokens, so that part is fine.

**D3 — handle `stop_reason == "refusal"`. P1.**
Opus 5 can decline with HTTP 200 and empty or partial content; anything reading
`content[0]` breaks. Branch to a halt with a readable reason. Optionally the
server-side `fallbacks` parameter.

**D4 — request-level details the spec leaves out. P2.**
Per-request `max_tokens`; `thinking.display` defaults to `"omitted"` so the
transcript shows empty thinking unless `"summarized"` is set; append
`response.content` **whole** so compaction blocks survive — worth a test,
because getting it wrong silently loses compaction state.

---

## E. Ceilings to document, not fix

These belong in the spec as stated limitations. Pretending otherwise is worse
than naming them.

**E1 — prompt injection has no fix.** LLMail-Inject ran 208,095 adaptive
submissions; models under 5% ASR on standard benchmarks collapsed — SecAlign
32%, GPT-4o 58%, GPT-5 mini 47%. arXiv:2510.09023 found published defences
largely unreliable under adaptive attack. The only structurally sound designs
(CaMeL, arXiv:2503.18813; the six patterns, arXiv:2506.08837) buy security by
removing the agent's ability to solve arbitrary tasks. Willison's framing is the
right one: in application security, 95% is a failing grade.

**E2 — restricted shell escape is not a boundary.** `CVE-2016-10243`
(whitelisted `mpost` could invoke arbitrary commands; removed from the whitelist
with no announcement) and `CVE-2023-32700` (LuaTeX, control implemented in Lua
and bypassed) are the same lesson twice. ADR 0009 already reaches the right
conclusion — the container is the barrier.

**E3 — a container is a weak boundary for a memory-unsafe C parser on hostile
input.** Per-job microVMs (Firecracker, ~179ms p50 snapshot restore) are the
real ceiling. Expensive, not urgent. Worth recording that Lumen's current
posture — `--network=none`, `--read-only`, `--cap-drop=ALL`, non-root,
`--pids-limit`, `--ulimit fsize`, memory cap, host-side watchdog killing by
container name — matches the published hardening list almost item for item, and
that Overleaf treated shipping *unsandboxed* compiles as a CVE
(`CVE-2024-45313`).

**E4 — review gates degrade to rubber-stamping** (~93% approval; OWASP ASI09).
B7 mitigates by making the diff per-file and salient; it does not solve it.

**E5 — LangGraph is not a durability story.** A run lives in one process and
dies with it; the checkpointer saves state and does nothing else — it will not
retry, redispatch, cap a tenant, or hold a schedule. That is why this design
hand-rolls leases and reclaim logic. Thoughtworks Technology Radar Vol. 34
(April 2026) moved LangGraph from Adopt down to **Trial**. Keeping it is
defensible — it is the vision document's decision and the graph shape is useful
— but the honest description is "LangGraph for the reasoning shape, our own
durable job layer underneath." If we would rather not own that layer, **DBOS**
commits workflow state and application data in one Postgres transaction, which
removes C5's gap entirely and Lumen is already on Postgres. Worth an ADR either
way.

---

## Corrections to my own earlier review

- B3 was filed as a layering nitpick. It is the largest functional hole.
- B7 was cut as YAGNI with the note that per-file accept "costs nothing to
  defer." It is the primary recovery path.
- I cited a "85% storage bloat" figure for LangGraph serialization. Those
  numbers were **measured wrong** (`json.dumps(dumpd(...))` rather than the
  msgpack path) and a maintainer refuted them with counter-measurements. The
  quadratic checkpoint-blob growth in C3 is separately documented and does hold.
- I recommended Programmatic Tool Calling as "the version of the
  code-execution pattern that fits." At five tools it is in Anthropic's
  documented weak-fit zone (τ²-bench: unchanged accuracy, **~8% higher cost**,
  "sequential single-call workflows do not benefit"), and it is **not
  ZDR-eligible, not HIPAA-eligible, with container data retained up to 30
  days** — a product decision about user theses, not a performance trade.
  Dropped; only the tool-signature changes (B8, C18, C19) survive from that
  round.
