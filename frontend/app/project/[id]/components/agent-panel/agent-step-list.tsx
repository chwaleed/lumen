"use client";

import { formatDuration, type AgentStep } from "@/app/project/[id]/use-agent-hook";

type AgentStepListProps = {
  steps: AgentStep[];
};

/**
 * The live transcript: node, tool, a one-line summary, duration.
 *
 * `message` *is* the summary -- the contract leaves `tool_input`/`tool_output`
 * out on purpose, so there is nothing here to expand into.
 */
export function AgentStepList({ steps }: AgentStepListProps) {
  if (steps.length === 0) {
    return null;
  }

  return (
    <ol aria-label="Agent steps" className="space-y-1.5">
      {steps.map((step) => (
        <li
          key={step.seq}
          data-agent-step={step.seq}
          className="rounded-lg border border-border bg-muted/20 px-2 py-1.5 text-xs"
        >
          <div className="flex items-center gap-1.5">
            <span className="rounded bg-primary/10 px-1.5 py-0.5 font-mono text-[0.65rem] text-primary">
              {step.node}
            </span>
            {step.tool_name ? (
              <span className="truncate font-mono text-[0.65rem] text-muted-foreground">
                {step.tool_name}
              </span>
            ) : null}
            <span className="ml-auto shrink-0 font-mono text-[0.65rem] text-muted-foreground">
              {formatDuration(step.duration_ms)}
            </span>
          </div>

          {step.message ? (
            <p className="mt-1 line-clamp-2 text-foreground">{step.message}</p>
          ) : null}
          {step.error ? <p className="mt-1 text-destructive">{step.error}</p> : null}
        </li>
      ))}
    </ol>
  );
}
