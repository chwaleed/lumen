# Documentation freeze plan

**Purpose:** stop the SDD from needing a rewrite every time the code moves, and sequence the
remaining build work against a scope that is decided once, in advance.

The SRS is submitted. The SDD was built on 23 November. This plan says what has to change in
the SDD so that it describes the project from start to end, what has to be built to make that
description true, and in what order.

Read with [roadmap.md](roadmap.md) (what gets built) and
[feature-inventory.md](feature-inventory.md) (what exists). Both need the refresh described in
§7 before any further chapter is written.

---

## 1. Why the SDD keeps changing

The cause was one sentence, `chapters/ch_4_SDD.tex:9`, which read:

> Each model in this chapter describes the system as built. The diagrams were produced from the
> implemented modules rather than drawn ahead of them [...]

That sentence made Chapter 4 a mirror of the repository. A mirror is invalidated by every
commit that adds a table, a service or a state. **154 commits have landed since `SDD.pdf` was
built**, so the mirror is already stale, and it would go stale again under any process that
left that sentence in place. It has been replaced (§2, point 1); the rest of this section
records the drift that accumulated underneath it and still has to be cleared.

### Drift that exists today

Verified against the code, not against intent:

| What the SDD says | What the code has |
|---|---|
| ERD "shows six entities" (`ch_4:252`) | 10 tables: `users`, `refresh_tokens`, `projects`, `file_entries`, `file_snapshots`, `compile_jobs`, `agent_tasks`, `agent_steps`, `agent_file_edits`, `agent_quick_edits` |
| Class diagram: 6 classes, no agent classes | `AgentTask`, `AgentStep`, `AgentFileEdit`, `AgentQuickEdit` all exist and are absent from the figure |
| "Behind it are five services" (`ch_4:73`) | 9 routers: auth, projects, file entries, file snapshots, uploads, archives, compiles, compile ops, agent |
| One state machine, the compile job | Two more are built and undocumented: `agent_tasks` has 7 states (`queued`, `running`, `awaiting_review`, `completed`, `rejected`, `failed`, `cancelled`), `agent_file_edits` has 4 (`pending`, `applied`, `conflicted`, `rejected`) |
| Level 2 DFD decomposes process 3.0, "the most complex process in the system" | Process 5.0, the agent, is now the most complex and has no Level 2 |
| Architecture figure has no place for import/export | `src/archives` implements FR-2.4 and ships |
| No durability layer in any figure | Runs are wrapped in DBOS workflows on a per-user queue, with a sweeper for stranded states |

### Claims in the SDD that are currently false

These matter more than the missing figures, because they are assertions about a delivered
system and the thesis is written in the completed voice.

| Claim | Reality |
|---|---|
| `ch_4:434` "All traffic between the browser and the server travels over HTTPS, and session tokens are held in cookies that client-side scripts cannot read" | `httpOnly: true` is unconditional, so the second half holds. The `Secure` flag is conditional and deliberately off until TLS and the final domain exist (`frontend/lib/auth/cookies.ts:14`) |
| Chapter 4 security section, read as a whole, implies hardened auth | No rate limiting anywhere in `backend/src`. No password reset, no email verification |
| Module 2 is described as owning the project lifecycle | No project delete endpoint exists |

Either these get built or the sentences get softened. §6 assumes built, because softening them
in a thesis that claims a finished system reads worse than the work costs.

---

## 2. The contract change

One rule, and everything else in this plan follows from it:

> **The SDD specifies the system. The code conforms to the SDD. Not the reverse.**

Three consequences:

1. **Reverse the provenance sentence** (`ch_4:9`). **Done.** It now reads:

   > Each model in this chapter specifies the system rather than reporting on it. The design of
   > each module was settled before that module was built, and the implementation conforms to
   > it, so the class diagram carries the attributes and operations the source provides, and
   > the schema diagram carries the column types and constraints the migrations create.

   This keeps the credibility claim of the original, that the figures carry real attributes and
   real constraints, and reverses the direction that caused the churn. A chapter that specifies
   the system cannot be falsified by the system.

   It also resolves an internal contradiction. Chapter 1 already states the design-first order
   in two places: "Requirements were collected and documented before development began"
   (`ch_1:371`) and "The database design began with an entity-relationship model [...] The
   model was normalised before creating the database tables" (`ch_1:365`). Chapter 4 claimed
   the opposite. An examiner reading both would have found it.

2. **Draw every diagram for the final system**, including the parts not yet built. A table that
   will exist appears in the ERD now. A service that will exist appears in the architecture
   figure now. After that, a commit can no longer invalidate a figure. Only a *scope change*
   can, and scope is frozen in §3.

3. **Anything in the SDD is a build commitment.** The thesis describes a delivered system, so a
   figure that shows a billing table is a promise to ship billing. This is the real cost of the
   freeze and the reason §9 asks for three decisions before any figure is redrawn.

### 2.1 When a build-time decision contradicts the design

This is the actual mechanism of the drift. The documentation is written first and the code is
built from it, but a decision taken at the keyboard quietly diverges from the figure, and the
figure is only noticed months later. Three rules, in order:

1. **Conform by default.** The design was settled deliberately, so a variation taken mid-build
   needs a reason beyond its being more convenient in the moment. Most on-spot decisions should
   simply be reverted to what the figure says.
2. **If the design is genuinely wrong, change both in the same commit.** The figure and the
   chapter text move with the code, never after it. A commit that changes the shape of the
   system and leaves the figure alone is the thing this plan exists to prevent.
3. **If it adds or removes an entity, it is a scope change,** not a detail. It goes through §9
   and it trips the check in §8, which is what forces rule 2 instead of relying on memory.

---

## 3. Frozen scope

### 3.1 The module count stays at five

The submitted SRS froze `FR-1.1` through `FR-5.2` and `UC-1.1` through `UC-5.1` across five
modules. Introducing a Module 6 for billing and a Module 7 for templates would renumber a
document that has already been handed in, and would restructure Chapters 2, 3 and 4 together.

So: **the five modules are permanent, and all future scope attaches as new leaf requirements
inside them. Additive only. Nothing is ever renumbered.**

### 3.2 Where every remaining capability lands

| Capability | Module | New ID | Source |
|---|---|---|---|
| Password reset, email verification, auth rate limiting | 1 Profile Management | FR-1.3 | Roadmap 6.2, 6.5 |
| Template catalogue, premium templates, entitlement checks | 2 Project and File Management | FR-2.5 | Roadmap Phase 5 |
| Project deletion | 2 Project and File Management | FR-2.6 | Roadmap 6.8 |
| Source to output sync (SyncTeX consumed), engines beyond pdfLaTeX | 3 Editing and Compilation | FR-3.4 | Inventory, Phase 1 remainder |
| Plan model, subscriptions, webhook to entitlement, billing portal | 4 Administration and Monitoring | FR-4.2 | Roadmap Phase 4 |
| Agent task metering and limit enforcement | 4 Administration and Monitoring | FR-4.3 | Roadmap 4.4 |
| Project index, structural navigation, selective context, cross-file operations | 5 Automated Agent | FR-5.3 | Roadmap Phase 3 |
| Citation safety, never invent a reference | 5 Automated Agent | FR-5.4 | Roadmap 3.5 |

Two gaps in the submitted SRS should be closed additively at the same time:

- **`UC-4.1` does not exist.** Chapter 3 jumps from Module 3 use cases to Module 5, so the
  operator has an activity diagram in Chapter 4 and no use case in Chapter 3. Add it.
- **`UC-5.2`** for review and accept of staged edits, which is built and has no use case.

### 3.3 Out of scope, permanently

Recorded so they stop being reconsidered. Anything on this list must never appear in a figure.

| Excluded | Why |
|---|---|
| Realtime collaboration | Single owner is sufficient for a thesis writer, and the build is large |
| Third-party template sellers | Seller onboarding, payouts, moderation, disputes |
| Mobile apps | The editor is desktop work |
| Visual verification with a vision model | See §9, decision 3 |
| Autonomous project creation from an outline | See §9, decision 3 |
| Snapshot pruning, recursive-CTE tree queries | Current approach holds at thesis scale |

---

## 4. Diagram freeze specification

Every figure, what it must contain after the freeze, and whether it needs redrawing. Sources
for the two TikZ figures are in `Figures/src/`; the rest are PDFs that need regenerating.

| Figure | Must contain | Action |
|---|---|---|
| `context-diagram` | Author, Operator. External: Language Model Provider, Object Storage, TeX Live Sandbox, **Payment Gateway**, **Email Delivery** | Redraw. Without the last two it changes twice more |
| `architecture-diagram` | Final service list: auth, projects, file tree, snapshots, uploads, archives, compiles, compile ops, agent, **billing**, **templates**. Plus the durability layer, the per-user run queue and the sweeper | Redraw |
| `class-diagram` | Existing 6 classes, plus `AgentTask`, `AgentStep`, `AgentFileEdit`, `AgentQuickEdit`, plus `Subscription`, `Entitlement`, `Template` | Redraw |
| `erd` | Final entity set, which is 10 tables today plus billing and template entities. Stop stating a count in the prose | Redraw |
| `database-schema-accounts` | `users`, `refresh_tokens`, `projects`, plus password reset and verification token columns or tables | Redraw |
| `database-schema-files` | `file_entries`, `file_snapshots` with `content_hash` and the unique version constraint | Redraw |
| `database-schema-jobs` | `compile_jobs` | No change |
| `database-schema-agent` | The four agent tables | **New** |
| `database-schema-billing` | Plans, subscriptions, entitlements, metering | **New**, if decision 1 is in |
| `dfd-level-1` | Five processes stay. Stores must add the agent tables and the billing tables | Redraw |
| `dfd-level-2` | Process 3.0 as today | No change |
| `dfd-level-2-agent` | Process 5.0 decomposed: context assembly, model turn, tool dispatch, overlay write, build and correct, review gate, finalise | **New** |
| `state-transition-compile-job` | As today, 4 terminal outcomes | No change |
| `state-transition-agent-task` | The 7 states in `agent/models.py:56` | **New** |
| `state-transition-file-edit` | The 4 overlay states in `agent/models.py:244` | **New** |
| `sequence-user-login` | As today | No change |
| `sequence-compile-project` | As today | No change |
| `sequence-agent-run` | Prompt to staged edits to review to accept, including the build and correct loop and the ceiling | **New**, this is the headline feature and has no sequence diagram |
| `sequence-checkout` | Checkout, webhook, entitlement write | **New**, if decision 1 is in |
| `activity-profile-management` | Add reset and verification branches | Redraw |
| `activity-project-file-management` | Add template catalogue selection and project deletion | Redraw |
| `activity-editing-compilation` | Add the sync branch | Redraw |
| `activity-administration-monitoring` | Add plan and metering enforcement | Redraw |
| `activity-automated-agent` | Add the review gate, the overlay, conflict handling and the index lookup | Redraw |
| `use-case` | Add UC-4.1, UC-5.2 and the new leaf requirements | Redraw, source is `Figures/src/use-case.tex` |

**Count: 5 new figures (7 with billing), 11 redrawn, 4 unchanged.** Do them in one pass, after
§9 is answered, and never again.

---

## 5. Chapter text edits

### Chapter 4, Software Design

| Location | Edit |
|---|---|
| `:9` | **Done.** Provenance paragraph reversed to the design-first wording in §2 |
| `:73` | "Behind it are five services" becomes the final service list from §4 |
| `:48` | Add Payment Gateway and Email Delivery to the three external services |
| `:152` | Key classes gains the agent classes and the billing classes |
| `:186` | After the compile job lifecycle, add the agent task and overlay edit lifecycles |
| `:213` | Process 5.0's stores gain the agent tables; process 4.0's gain metering |
| `:217` | Drop "the most complex process in the system", since process 5.0 now is |
| `:252` | "shows six entities" becomes a statement that does not count |
| `:265` | Three schema figures becomes four or five |
| `:369-375` | Core data collection gains the agent tables and the billing tables |
| `:429-437` | Security bullets reworded to exactly what §6 will have built. Keep the httpOnly claim, and state HTTPS as a deployment property rather than an implementation one |
| `:290` | Leave the data dictionary as one representative table. It is already framed as representative, so new tables never force an edit here. This is the one part of the chapter that is already stable |

### Chapter 2, Problem Definition

The five module descriptions (`:112` to `:185`) must name the capabilities from §3.2, so that
Chapter 2's scope and Chapter 4's design agree. If Chapter 2 omits billing and Chapter 4 shows
a billing table, an examiner has found an inconsistency.

### Chapter 3, Requirements

Additive only: the new FRs and UCs from §3.2, and the traceability matrix at `:871` extended to
cover them. Existing IDs keep their numbers and their text.

### Prose rules for all of it

Completed voice throughout, no work in progress. No em dashes. Nothing that reads as generated.

---

## 6. Build plan onward

Ordered so each stage runs against a working system, which is the incremental model Chapter 4
already claims. Every stage exists because the frozen SDD promises it.

### Stage A. Close out Module 5's surface

Mostly landed across the last 154 commits. What remains is verification rather than
construction: the review and accept path end to end in a browser, cancellation keeping partial
work, and the transcript reading correctly for a multi-step run.

**Done when:** a deliberately broken three-file project is repaired by the agent, every edit was
visible before it landed, and the run's cost is recorded.

### Stage B. Module 5 on large projects (FR-5.3, FR-5.4)

The differentiator, and the part the SDD's agent figures will promise. Project index covering
the `\input` graph, the label and cite map and the section tree. Structural navigation.
Selective context. Cross-file operations. Citation verification against the `.bib`.

**Done when:** the benchmark in the SRS success metrics passes on a real 100 page, 60 file
thesis with a cross-cutting change.

### Stage C. The security claims (FR-1.3, FR-2.6)

These are the items Chapter 4 already asserts or implies, so they are the highest priority after
Stage A regardless of how §9 is answered: auth rate limiting, password reset, email
verification, the `Secure` cookie flag once TLS exists, and project deletion.

### Stage D. Module 3 remainder (FR-3.4)

Consume the SyncTeX output that is already produced, so source and output stay in step. Test
and support xelatex and lualatex, which are already wired and stored per project.

### Stage E. Billing (FR-4.2, FR-4.3)

Only if decision 1 is in. Plan model, Checkout, webhook to entitlement with subscription state
authoritative in our own database, metering, portal, and graceful limit behaviour that never
costs a user their work.

### Stage F. Templates as a catalogue (FR-2.5)

Only if decision 2 is in. Catalogue with browse, preview, search and categories. Premium
templates as one-time permanent purchases. Entitlement checks independent of subscription
state. First-party supply only.

### Stage G. CI and test parity

Cheap, and everything above depends on not silently breaking. Run the suite automatically, and
run the backend tests against Postgres rather than the SQLite fallback, which `CLAUDE.md`
already warns drifts from production.

### Then the remaining chapters

Chapters 5, 6 and 7 are written and currently commented out of `main.tex`. They get rewritten,
not merely uncommented, once Stages A through D are done, because they describe implementation
and testing of a system that has changed.

| Chapter | Depends on | Notes |
|---|---|---|
| 5 Implementation | Stages A to D complete | Written from a refreshed feature inventory, not from the current one |
| 6 Testing | Stage G | Test counts must be generated at write time, never quoted from memory |
| 7 Conclusion | 5 and 6 | Shortest chapter, currently 54 lines |
| Appendix A, B | Final text frozen | Turnitin and AI writing reports run last |
| Appendix C | Final code | Source dump |

`build.sh` already handles the scopes: `./build.sh SRS`, `./build.sh SDD`, and
`./build.sh Full` for the final document. Uncomment the chapter and appendix blocks in
`main.tex` for the full build.

---

## 7. Refresh the internal docs before writing any chapter

`feature-inventory.md` currently says **"The agent has not started"** and marks the whole agent
tool loop as not built. The agent graph, nine tools, durability, sweeper, overlay, review gate,
transcript and quick edit have all landed. It also quotes 368 tests.

This matters because the thesis chapters are written from these documents. **A stale inventory
is the mechanism by which a false claim reaches the thesis.** Before Chapter 5 is written:

1. Re-derive `feature-inventory.md` from the code, including a freshly counted test total.
2. Mark Phase 2 in `roadmap.md` with its real status and date.
3. Reconcile `docs/sdd.md`, whose header still splits at "§1 to 7 describe the implementation,
   §8 designs the unbuilt subsystems". Under §2's contract that split should not exist.

---

## 8. The check that keeps it frozen

One runnable check, not a review habit. The failure mode is a table appearing in the code that
the SDD does not declare, so test exactly that:

- A frozen list of entity names lives next to a test.
- The test collects `__tablename__` from `backend/src/**/models.py` and compares.
- A new table fails it. The fix is either to revert the table or to take it through §9 and
  update the figures. What it can no longer do is land silently and quietly falsify a figure.

This is the whole enforcement mechanism. Everything else in this plan is a one-time pass.

---

## 9. Decisions needed before any figure is redrawn

Each one changes what gets drawn and what gets built. They cannot be deferred past the start of
§4, because they determine the contents of the context diagram, the ERD and the class diagram.

**Decision 1. Is billing in the final system?**
In means Stage E gets built, the context diagram gains a payment gateway, and the schema gains
billing tables. Out means the thesis describes a system with fair-use ceilings and no
commercial layer, which is defensible for a final year project and removes the largest
remaining build. Recommendation: **out**, and keep metering (FR-4.3) in, because per-task cost
accounting already exists in `agent/budget.py` and supports the fair-use claims the SDD makes.

**Decision 2. Is the template catalogue in?**
Template seeding is built and six templates ship. A catalogue with purchases is a product
feature, not a thesis one. Recommendation: **out**, keep seeding, and drop the catalogue
figures.

**Decision 3. Are visual verification and autonomous project creation in?**
Both are in the feature inventory as planned and both are large. Recommendation: **out**, as
recorded in §3.3.

If all three are answered as recommended, the freeze needs **5 new figures and 11 redraws**, and
Stages E and F disappear from the build plan. If billing is in, add 2 figures and Stage E.

---

## Summary

| | |
|---|---|
| Root cause | `ch_4:9` committed the chapter to mirroring the repository |
| Fix | Reverse that sentence (**done**), draw every figure for the final system, freeze scope |
| Scope rule | Five modules forever, additive leaf requirements, nothing renumbered |
| One-time cost | 5 new figures, 11 redraws, text edits in Chapters 2, 3 and 4 |
| Enforcement | One test comparing declared entities against `__tablename__` |
| Blocked on | The three decisions in §9 |
