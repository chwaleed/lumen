"use client";

import { ChevronRight } from "lucide-react";
import {
  formatDuration,
  type AgentStep,
  type AgentStepDetail,
} from "@/app/project/[id]/use-agent-hook";

type AgentToolCallProps = {
  step: AgentStep;
  /** Undefined until this row has been opened, null while it is loading. */
  detail: AgentStepDetail | null | undefined;
  onExpand: () => void;
};

/** A payload as text. Tool inputs and outputs are JSON objects, not strings. */
function format(payload: unknown) {
  return typeof payload === "string" ? payload : JSON.stringify(payload, null, 2);
}

function Payload({ label, value }: { label: string; value: unknown }) {
  return (
    <div className="space-y-0.5">
      <p className="text-[0.65rem] uppercase tracking-wider text-muted-foreground">{label}</p>
      {/* The sidebar is ~260px: a file body has to scroll inside the row
          rather than push the sidebar wider. */}
      <pre className="max-h-48 overflow-auto rounded border border-border bg-background p-1.5 font-mono text-[0.65rem] leading-relaxed text-foreground">
        {format(value)}
      </pre>
    </div>
  );
}

/**
 * One tool call inside a turn's group, expandable into its payload.
 *
 * `<details>` rather than a controlled collapsible: open/closed is exactly
 * what the element already does, keyboard and all. The payload is fetched on
 * the first open and cached in the store, so closing and reopening costs
 * nothing.
 */
export function AgentToolCall({ step, detail, onExpand }: AgentToolCallProps) {
  return (
    <details
      data-agent-step={step.seq}
      className="group/call"
      onToggle={(event) => {
        if (event.currentTarget.open) {
          onExpand();
        }
      }}
    >
      <summary className="flex cursor-pointer list-none items-center gap-1 rounded px-1 py-0.5 hover:bg-muted">
        <ChevronRight className="size-3 shrink-0 text-muted-foreground transition-transform group-open/call:rotate-90" />
        <span className="shrink-0 font-mono text-[0.65rem] text-foreground">
          {step.tool_name ?? step.node}
        </span>
        {step.summary ? (
          <span className="truncate text-[0.65rem] text-muted-foreground" title={step.summary}>
            {step.summary}
          </span>
        ) : null}
        <span className="ml-auto shrink-0 font-mono text-[0.65rem] text-muted-foreground">
          {formatDuration(step.duration_ms)}
        </span>
      </summary>

      <div className="space-y-1 py-1 pl-4">
        {/* A failed call is never silently blank, open or closed. */}
        {step.error ? <p className="text-[0.65rem] text-destructive">{step.error}</p> : null}

        {detail === undefined || detail === null ? (
          <p className="text-[0.65rem] text-muted-foreground">Loading...</p>
        ) : detail.payload_pruned ? (
          <p className="text-[0.65rem] text-muted-foreground">
            Detail no longer retained for this run.
          </p>
        ) : detail.tool_input === null && detail.tool_output === null ? (
          // Not pruned and no payload means the step never had one, which is
          // the normal case rather than a fault -- so show its own text if it
          // has any. The two read the same if you only test for null.
          <p className="text-[0.65rem] text-muted-foreground">
            {detail.message ?? "No detail recorded."}
          </p>
        ) : (
          <>
            {detail.tool_input === null ? null : (
              <Payload label="Input" value={detail.tool_input} />
            )}
            {detail.tool_output === null ? null : (
              <Payload label="Result" value={detail.tool_output} />
            )}
          </>
        )}
      </div>
    </details>
  );
}
