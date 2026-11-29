# Architecture decision records

One file per decision that was non-obvious, costly to reverse, or likely to be questioned
later. The point is to preserve the *reasoning*, so a future reader can tell a deliberate
choice from an accident — and knows what would have to change for the choice to be wrong.

## Index, by subject

Grouped because that is how a decision gets looked for — "what did we decide about
compiling?" rather than "what was number nine?". The numeric list follows.

### Compilation — see [`features/compilation/`](../features/compilation/)

| ADR | Decision |
|---|---|
| [0008](0008-latex-compiler-stack.md) | Compile with latexmk and pdfTeX on pinned TeX Live, isolated per compile |
| [0009](0009-use-restricted-shell-escape.md) | Use restricted shell escape, not disabled |
| [0010](0010-one-compile-profile.md) | One compile profile, not two |
| [0011](0011-postgres-as-the-compile-queue.md) | Postgres is the compile queue, not Redis |

### The agent — see [`features/agent/`](../features/agent/)

| ADR | Decision |
|---|---|
| [0007](0007-append-only-full-content-snapshots.md) | Keep append-only full-content snapshots, defer compressing them |
| [0012](0012-dbos-for-durability-not-for-replay.md) | DBOS for durability, but not for step replay |

ADR 0007 governs the snapshots the agent's accept path writes, and 0002 governs when its
migrations run — a decision can serve more than one area, which is why they live in one
numbered sequence rather than inside the feature folders.

### API and data

| ADR | Decision |
|---|---|
| [0002](0002-run-migrations-at-application-startup.md) | Run migrations at application startup |
| [0003](0003-return-404-for-another-users-resource.md) | Return 404, not 403, for another user's resource |
| [0006](0006-report-missing-api-messages-as-null.md) | Report a missing API message as null |
| [0007](0007-append-only-full-content-snapshots.md) | Keep append-only full-content snapshots |

### Tooling and tests — see [`testing/strategy.md`](../testing/strategy.md)

| ADR | Decision |
|---|---|
| [0001](0001-bun-as-the-frontend-package-manager.md) | bun as the frontend package manager |
| [0004](0004-feature-folders-for-tests.md) | Organise tests by feature, not by type |
| [0005](0005-screenshots-as-e2e-proof.md) | E2E tests capture named screenshots as proof |

## Index, by number

| ADR | Decision | Status |
|---|---|---|
| [0001](0001-bun-as-the-frontend-package-manager.md) | bun as the frontend package manager | Accepted |
| [0002](0002-run-migrations-at-application-startup.md) | Run migrations at application startup | Accepted |
| [0003](0003-return-404-for-another-users-resource.md) | Return 404, not 403, for another user's resource | Accepted |
| [0004](0004-feature-folders-for-tests.md) | Organise tests by feature, not by type | Accepted |
| [0005](0005-screenshots-as-e2e-proof.md) | E2E tests capture named screenshots as proof | Accepted |
| [0006](0006-report-missing-api-messages-as-null.md) | Report a missing API message as null | Accepted |
| [0007](0007-append-only-full-content-snapshots.md) | Keep append-only full-content snapshots, defer compressing them | Accepted |
| [0008](0008-latex-compiler-stack.md) | Compile with latexmk and pdfTeX on pinned TeX Live, isolated per compile | Accepted |
| [0009](0009-use-restricted-shell-escape.md) | Use restricted shell escape, not disabled | Accepted |
| [0010](0010-one-compile-profile.md) | One compile profile, not two | Accepted |
| [0011](0011-postgres-as-the-compile-queue.md) | Postgres is the compile queue, not Redis | Accepted |
| [0012](0012-dbos-for-durability-not-for-replay.md) | DBOS for durability, but not for step replay | Accepted |

**Why these stay flat and numbered** rather than moving into the feature folders they
govern: an ADR is identified by its number everywhere it is cited — in code comments, in
plans, in other ADRs — and that number is only unique in one sequence. Several of them also
govern more than one area. The grouping above gives findability without giving up the
identifier.

## Writing one

Copy the shape of an existing record: **Context** (the forces, including the option you
rejected), **Decision** (what was chosen, in the present tense), **Consequences** (what this
buys, what it costs, and what would make it wrong).

Keep them short. If the consequences section has no cost in it, the decision probably
wasn't hard enough to need a record.

## Changing one

**ADRs are append-only.** Never rewrite a record to match a new decision — that erases the
reasoning chain, which is the only thing the file was for.

To change course: write a new ADR, reference the old one, and edit the old one's status to
`Superseded by ADR NNNN`. That one status line is the only permitted edit.

Statuses: `Proposed`, `Accepted`, `Superseded by ADR NNNN`, `Deprecated`.
