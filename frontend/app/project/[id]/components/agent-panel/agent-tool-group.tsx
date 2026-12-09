"use client";

import { ChevronRight } from "lucide-react";
import {
  detailKey,
  type AgentStep,
  type AgentStepDetailState,
} from "@/app/project/[id]/use-agent-hook";
import { AgentToolCall } from "./agent-tool-call";

type AgentToolGroupProps = {
  /** The message these calls belong to: `seq` alone repeats across messages. */
  taskId: number;
  calls: AgentStep[];
  details: Record<string, AgentStepDetailState | undefined>;
  onExpand: (taskId: number, seq: number) => void;
};

/**
 * One turn's tool calls, collapsed into a single row.
 *
 * All of an iteration's calls live here, not one row each: a turn that reads
 * two files and edits one is still one thing the model did, and the transcript
 * reads as a conversation rather than a log.
 */
export function AgentToolGroup({ taskId, calls, details, onExpand }: AgentToolGroupProps) {
  const failed = calls.filter((call) => call.error).length;

  return (
    <details data-agent-tool-group className="group/group rounded-lg border border-border bg-muted/20 px-1.5 py-1">
      <summary className="flex cursor-pointer list-none items-center gap-1 text-[0.7rem] text-muted-foreground">
        <ChevronRight className="size-3 shrink-0 transition-transform group-open/group:rotate-90" />
        <span>
          {calls.length} tool {calls.length === 1 ? "call" : "calls"}
        </span>
        {failed > 0 ? <span className="text-destructive">· {failed} failed</span> : null}
      </summary>

      <div className="mt-1 space-y-0.5">
        {calls.map((call) => (
          <AgentToolCall
            key={call.seq}
            step={call}
            detail={details[detailKey(taskId, call.seq)]}
            onExpand={() => onExpand(taskId, call.seq)}
          />
        ))}
      </div>
    </details>
  );
}
