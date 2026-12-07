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
  /** The message whose transcript is loaded; the rest show what they did. */
  openId: number | undefined;
  steps: AgentStep[];
  details: Record<number, AgentStepDetailState | undefined>;
  onOpen: (taskId: number) => void;
  onExpand: (seq: number) => void;
};

/**
 * One conversation, read top to bottom.
 *
 * An earlier message renders as what was asked and what came of it, and its
 * steps are one click away rather than all on screen at once -- a thread of ten
 * messages would otherwise be a hundred tool rows to scroll past to reach the
 * composer. Only the open message carries its full transcript, which is also
 * what keeps `details` safe: it is keyed by step seq, and seq restarts at 1 in
 * every run.
 *
 * `messages` is the open task alone for a one-off run, so this is the only
 * transcript surface the panel has rather than a second one beside it.
 */
export function AgentThread({
  messages,
  openId,
  steps,
  details,
  onOpen,
  onExpand,
}: AgentThreadProps) {
  return (
    <div aria-label="Agent conversation" className="space-y-2.5">
      {messages.map((message) =>
        message.id === openId ? (
          <AgentTranscript
            key={message.id}
            prompt={message.prompt}
            steps={steps}
            details={details}
            onExpand={onExpand}
          />
        ) : (
          <div key={message.id} data-agent-message={message.id} className="space-y-1">
            <button
              type="button"
              title="Show this message's steps"
              className="w-full rounded-lg bg-primary/10 px-2 py-1.5 text-left text-xs text-foreground hover:bg-primary/20"
              onClick={() => onOpen(message.id)}
            >
              <span className="line-clamp-3">{message.prompt}</span>
            </button>

            {/* Markdown, like everything else the model writes: the summary is
                the one paragraph of an earlier turn a user re-reads. */}
            {message.summary ? <AgentMarkdown source={message.summary} /> : null}
          </div>
        )
      )}
    </div>
  );
}
