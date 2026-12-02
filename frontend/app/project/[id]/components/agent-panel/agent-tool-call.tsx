"use client";

import { useEffect, useState } from "react";
import { ChevronRight } from "lucide-react";
import {
  formatDuration,
  type AgentStep,
  type AgentStepDetailState,
} from "@/app/project/[id]/use-agent-hook";

type AgentToolCallProps = {
  step: AgentStep;
  /** Undefined until something has asked for this row's payload. */
  detail: AgentStepDetailState | undefined;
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
 * what the element already does, keyboard and all -- but `open` is held in
 * React too, because the fetch is driven by "this row is open and has no
 * payload" rather than by the toggle that opened it. The toggle alone is an
 * edge, and an edge fires once: a row left open while its payload is dropped
 * (a run switch clears them) would sit on "Loading..." for ever with nothing
 * on the wire. The store makes the ask idempotent, so asking on every render
 * that still has nothing to show costs one no-op.
 */
export function AgentToolCall({ step, detail, onExpand }: AgentToolCallProps) {
  const [open, setOpen] = useState(false);

  useEffect(() => {
    if (open && detail === undefined) {
      onExpand();
    }
  }, [open, detail, onExpand]);

  return (
    <details
      data-agent-step={step.seq}
      className="group/call"
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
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

        {detail === undefined || detail.state === "loading" ? (
          <p className="text-[0.65rem] text-muted-foreground">Loading...</p>
        ) : detail.state === "failed" ? (
          // Said out loud with a way out, rather than a spinner that outlives
          // the request behind it.
          <p className="text-[0.65rem] text-muted-foreground">
            {detail.message}{" "}
            <button
              type="button"
              className="cursor-pointer underline hover:text-foreground"
              onClick={onExpand}
            >
              Retry
            </button>
          </p>
        ) : detail.detail.payload_pruned ? (
          <p className="text-[0.65rem] text-muted-foreground">
            Detail no longer retained for this run.
          </p>
        ) : detail.detail.tool_input === null && detail.detail.tool_output === null ? (
          // Not pruned and no payload means the step never had one, which is
          // the normal case rather than a fault -- so show its own text if it
          // has any. The two read the same if you only test for null.
          <p className="text-[0.65rem] text-muted-foreground">
            {detail.detail.message ?? "No detail recorded."}
          </p>
        ) : (
          <>
            {detail.detail.tool_input === null ? null : (
              <Payload label="Input" value={detail.detail.tool_input} />
            )}
            {detail.detail.tool_output === null ? null : (
              <Payload label="Result" value={detail.detail.tool_output} />
            )}
          </>
        )}
      </div>
    </details>
  );
}
