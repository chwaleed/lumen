"use client";

import type { AgentTask } from "@/app/project/[id]/use-agent-hook";

type AgentTotalsProps = {
  task: AgentTask;
};

/**
 * Iterations and compiles -- the two ceilings a user can act on.
 *
 * No cost tile, by product decision: a dollar figure invites the user to
 * audit a price they never agreed to and cannot change after the fact. What
 * they *can* act on while a run is still going is that it has gone long, and
 * `task.costly` already says exactly that in the panel's own words.
 */
export function AgentTotals({ task }: AgentTotalsProps) {
  const totals = [
    { label: "Iterations", value: `${task.iterations_used}/${task.max_iterations}` },
    { label: "Compiles", value: `${task.compiles_used}/${task.max_compiles}` },
  ];

  return (
    <dl aria-label="Run totals" className="grid grid-cols-2 gap-2">
      {totals.map((total) => (
        <div key={total.label} className="rounded-lg border border-border bg-muted/30 px-2 py-1.5">
          <dt className="text-[0.65rem] uppercase tracking-wider text-muted-foreground">
            {total.label}
          </dt>
          <dd className="font-mono text-xs text-foreground">{total.value}</dd>
        </div>
      ))}
    </dl>
  );
}
