"use client";

import {
  groupSteps,
  type AgentStep,
  type AgentStepDetailState,
} from "@/app/project/[id]/use-agent-hook";
import { AgentMarkdown } from "./agent-markdown";
import { AgentToolGroup } from "./agent-tool-group";

type AgentTranscriptProps = {
  /** The message these steps belong to, which is half of every detail key. */
  taskId: number;
  /** The prompt, rendered as the message the user sent. */
  prompt: string;
  steps: AgentStep[];
  details: Record<string, AgentStepDetailState | undefined>;
  onExpand: (taskId: number, seq: number) => void;
};

/**
 * The run as a chat: the prompt, then each turn's text with that turn's tool
 * calls collapsed beneath it.
 *
 * Grouping is `groupSteps`' job and is unit-tested there -- this only lays the
 * turns out. `observe` steps never reach here: they are iteration and token
 * accounting with no text, so they would render as a blank bubble per
 * iteration.
 */
export function AgentTranscript({
  taskId,
  prompt,
  steps,
  details,
  onExpand,
}: AgentTranscriptProps) {
  const turns = groupSteps(steps).filter(
    (turn) => turn.message || turn.error || turn.calls.length > 0
  );

  return (
    <ol aria-label="Agent transcript" className="space-y-2.5">
      {/* Right-aligned and only as wide as it needs to be: in a thread of
          several exchanges, which turn is yours has to be readable at a
          glance, and at ~260px that is what tells the two apart. */}
      <li className="ml-auto w-fit max-w-[85%] rounded-lg bg-primary/10 px-2 py-1.5 text-xs text-foreground">
        {prompt}
      </li>

      {turns.map((turn) => (
        <li key={turn.seq} data-agent-turn={turn.seq} className="space-y-1">
          {/* The agent writes markdown, so it is rendered as markdown:
              headings, fenced code, inline code, highlights. */}
          {turn.message ? <AgentMarkdown source={turn.message} /> : null}

          {turn.error ? <p className="text-xs text-destructive">{turn.error}</p> : null}

          {turn.calls.length > 0 ? (
            <AgentToolGroup
              taskId={taskId}
              calls={turn.calls}
              details={details}
              onExpand={onExpand}
            />
          ) : null}
        </li>
      ))}
    </ol>
  );
}
