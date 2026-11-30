# Lumen documentation

## The two core documents

| | |
|---|---|
| **[Software Requirements Specification](srs.md)** | *What* Lumen must do. Numbered, traceable requirements with their implementation status, plus the known gaps. |
| **[Software Design Document](sdd.md)** | *How* it does it. Architecture, data design, detailed design of the non-obvious algorithms, security design. Cites SRS requirement IDs throughout. |

Read the SRS first, then the SDD. Everything else here supports those two.

> The SRS specifies the **complete product** — the two primary features (LaTeX compilation
> and agentic AI) plus templates — and marks each requirement as Implemented, Partial,
> Required, `[PROPOSED]` or `[ASSUMED]`. The SDD describes the built system in §1–7 and
> designs the unbuilt subsystems in §8. Neither pretends an intention is a fact.

## Everything else

Grouped by **subject**, not by document kind. A feature's research, plan, design and
evidence sit together, because that is how they are read — nobody looks for "the plans",
they look for "the compile work".

```
docs/
  srs.md                       requirements
  sdd.md                       design
  decisions/                   ADRs — why specific choices were made
    README.md                    indexed by subject AND by number
  features/                    one folder per area of the product
    agent/
      vision.md                  assessment of the autonomous-agent direction
      design.md                  the agreed design, and what it rejected
      design-review-findings.md  what a security and practice review found in it
      phase-1-staging-and-apply.md   plan: the overlay, accept, reject, undo
      phase-1-gate-evidence.md       proof that each Phase 1 acceptance test holds
      phase-2-the-nine-tools.md      plan: the tools the agent calls
    compilation/
      plan.md                    Phase 1, milestone by milestone
      compiler-selection.md      which compiler to build on, and why
      compiler-research-prompt.md  the same question, portable to other models
    editor/
      2026-10-09-audit.md        editor and preview, audited against the code
    import-export/
      plan.md                    project archive import and export
  product/                     the product, not the implementation
    requirements.md              users, business model, scope
    roadmap.md                   the order of work, and the risks that set it
    feature-inventory.md         what the product does today, from the code
    competitive-analysis.md      the field, and where Lumen sits in it
  testing/strategy.md          what we test, what we don't, and why
  operations/
    deployment.md              how a release reaches a server
    runbook.md                 routine tasks and first responses
```

### Adding a document

Put it in the folder for the **thing it is about**. A new plan for the agent goes in
`features/agent/`, beside the design it implements and the evidence it will produce — not
in a folder of plans. If it is about an area that has no folder yet, make one.

Two things stay outside that rule, deliberately:

- **ADRs** keep one flat numbered sequence in `decisions/`. An ADR is cited by number from
  code comments and from other ADRs, and that number is only unique in one sequence.
  Several also govern more than one area. `decisions/README.md` groups them by subject so
  they are still findable.
- **The SRS and SDD** stay at the root of `docs/`, because they span everything and are the
  two documents to read first.

## What goes where

Duplicated docs rot in opposite directions, so the split is deliberate.

| Location | Holds | Changes when |
|---|---|---|
| `README.md` (root, `backend/`, `frontend/`) | **How to work here** — setup, commands, layout | the tooling changes |
| `CLAUDE.md` | **Working standards** — commit discipline, conventions; loaded by agents each session | a convention changes |
| `docs/` | **What, why, and what's next** | a requirement, design or plan changes |

Rule of thumb: if a new contributor needs it in their first hour, it belongs in a README.
If they need it before changing a design, it belongs here.

## Maintaining these

- **The SRS and SDD describe the present.** Update them in the same commit as the change
  they describe. A design document that lags the code is worse than none, because it is
  believed.
- **ADRs are append-only.** Never rewrite one to match a new decision — write a new ADR and
  mark the old superseded. See [decisions/README.md](decisions/README.md).
- **`STATUS: TEMPLATE` pages** have headings and no content. They exist so the gap is
  visible rather than forgotten. Fill them in; don't delete the headings.
- **Don't restate a README.** Link to it. Commands live in READMEs; reasoning lives here.

## Current state, honestly

| Area | Status |
|---|---|
| SRS, SDD, ADRs | Written and current — SRS covers the complete product, built and unbuilt |
| Product requirements, roadmap | Defined. Prices and dates remain open |
| Testing strategy | Current — 188 backend (+1 opt-in `texlive`), 156 frontend unit, 24 e2e |
| Operations | Written; describes a deployment that does not exist yet |
| **LaTeX compilation** (primary) | **Built.** Phase 1 complete — see [features/compilation/plan.md](features/compilation/plan.md). Not yet driven through a browser end to end |
| **Agentic AI** (primary) | **UI shell only.** Nothing answers a prompt |
| Billing | **Not started** |
| CI | **None.** Deploy workflow commented out; nothing runs the tests |
| Secure cookies | **Disabled** deliberately; must be enabled before public deployment |
| Test database parity | **Gap.** Tests on SQLite, production on Postgres 16 |
