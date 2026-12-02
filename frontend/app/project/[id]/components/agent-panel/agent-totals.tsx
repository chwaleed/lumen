"use client";

import { formatCost, type AgentTask } from "@/app/project/[id]/use-agent-hook";

type AgentTotalsProps = {
  task: AgentTask;
};

/** Iterations, compiles and cost -- the three ceilings a user can feel. */
export function AgentTotals({ task }: AgentTotalsProps) {
  const totals = [
    { label: "Iterations", value: `${task.iterations_used}/${task.max_iterations}` },
    { label: "Compiles", value: `${task.compiles_used}/${task.max_compiles}` },
    { label: "Cost", value: formatCost(task.cost_microdollars) },
  ];

  return (
    <dl aria-label="Run totals" className="grid grid-cols-3 gap-2">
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
