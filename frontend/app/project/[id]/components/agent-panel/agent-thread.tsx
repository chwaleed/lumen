"use client";

import type {
  AgentStep,
  AgentStepDetailState,
  AgentTask,
} from "@/app/project/[id]/use-agent-hook";
import { AgentMarkdown } from "./agent-markdown";
import { AgentTranscript } from "./agent-transcript";

type AgentThreadProps = {
  /** The conversation's messages, oldest first. */
  messages: AgentTask[];
  /** Every loaded transcript, keyed by the message it belongs to. */
  steps: Record<number, AgentStep[] | undefined>;
  details: Record<string, AgentStepDetailState | undefined>;
  /** What the run is doing right now, or null when nothing is in flight. */
  activity: string | null;
  onExpand: (taskId: number, seq: number) => void;
};

/**
 * One conversation, read top to bottom, nothing collapsed.
 *
 * Every message renders in full -- the prompt, the model's text, its tool
 * groups and its summary -- because that is what a chat is: a follow-up adds
 * to the column, it does not replace what is above it. The tool groups are
 * themselves collapsed, so ten messages is ten answers and ten one-line tool
 * summaries rather than a hundred rows.
 *
 * `messages` is the open task alone for a one-off run, so this is the only
 * transcript surface the panel has rather than a second one beside it.
 */
export function AgentThread({
  messages,
  steps,
  details,
  activity,
  onExpand,
}: AgentThreadProps) {
  return (
    <div aria-label="Agent conversation" className="space-y-3">
      {messages.map((message) => (
        <div key={message.id} data-agent-message={message.id} className="space-y-1.5">
          <AgentTranscript
            taskId={message.id}
            prompt={message.prompt}
            steps={steps[message.id] ?? []}
            details={details}
            onExpand={onExpand}
          />

          {/* The message's ending, under the transcript it ends. Markdown,
              like everything else the model writes: the summary is the one
              paragraph of a turn a user actually re-reads. */}
          {message.summary ? <AgentMarkdown source={message.summary} /> : null}

          {message.halt_reason ? (
            <p className="text-xs text-muted-foreground">
              Stopped early: {message.halt_reason}
            </p>
          ) : null}
        </div>
      ))}

      {/* Where the next answer will appear, the way a typing indicator sits at
          the foot of a chat. One quiet line, and gone the moment the run is no
          longer in flight -- a stuck "Thinking..." is worse than none. */}
      {activity ? (
        <p role="status" data-agent-activity className="text-xs text-muted-foreground">
          {activity}
        </p>
      ) : null}
    </div>
  );
}
