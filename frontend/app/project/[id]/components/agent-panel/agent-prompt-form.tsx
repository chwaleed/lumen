"use client";

import { ArrowUp, Square } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import {
  AgentInlinePicker,
  type InlineOption,
} from "@/app/project/[id]/components/agent-panel/agent-inline-picker";
import type { AgentMode, AgentModel } from "@/app/project/[id]/use-agent-hook";

type AgentPromptFormProps = {
  prompt: string;
  mode: AgentMode;
  model: AgentModel;
  // True while the run is queued or running: submit becomes cancel.
  inFlight: boolean;
  disabled: boolean;
  onPromptChange: (prompt: string) => void;
  onModeChange: (mode: AgentMode) => void;
  onModelChange: (model: AgentModel) => void;
  onSubmit: () => void;
  onCancel: () => void;
};

/**
 * The three models, in capability order.
 *
 * Labels are the short names a user recognises, not the API ids -- the id is
 * what goes on the wire and reads as noise in a 200px row. Each gets one line
 * of description so choosing does not require already knowing the lineup.
 */
const MODELS: InlineOption<AgentModel>[] = [
  { value: "claude-opus-5", label: "Opus 5", description: "For complex work" },
  { value: "claude-sonnet-5", label: "Sonnet 5", description: "Most efficient" },
  {
    value: "claude-haiku-4-5",
    label: "Haiku 4.5",
    description: "Fastest for quick answers",
  },
];

/**
 * The two modes.
 *
 * "Manual" reads better than "Review" next to "Auto" -- the pair is about who
 * applies the change, and "review" is the thing you do, not the setting. The
 * VALUE stays `review`: it is the API's enum, the column's content, and what
 * every stored row already says.
 */
const MODES: InlineOption<AgentMode>[] = [
  {
    value: "review",
    label: "Manual",
    description: "Show me the diff before anything is written",
  },
  { value: "auto", label: "Auto", description: "Apply the changes without asking" },
];

export function AgentPromptForm({
  prompt,
  mode,
  model,
  inFlight,
  disabled,
  onPromptChange,
  onModeChange,
  onModelChange,
  onSubmit,
  onCancel,
}: AgentPromptFormProps) {
  return (
    <div className="space-y-2 border-t border-border bg-background p-3">
      <div className="relative">
        <Textarea
          aria-label="Agent prompt"
          placeholder="Tell the agent what to change..."
          className="min-h-[76px] resize-none pr-10 text-sm"
          value={prompt}
          disabled={inFlight}
          onChange={(event) => onPromptChange(event.target.value)}
          onKeyDown={(event) => {
            // Enter submits, shift+Enter keeps a multi-line prompt possible.
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              onSubmit();
            }
          }}
        />
        {inFlight ? (
          <Button
            size="icon-sm"
            variant="destructive"
            className="absolute bottom-2 right-2"
            onClick={onCancel}
          >
            <Square className="size-3.5" />
            <span className="sr-only">Cancel run</span>
          </Button>
        ) : (
          <Button
            size="icon-sm"
            className="absolute bottom-2 right-2"
            disabled={disabled || prompt.trim().length === 0}
            onClick={onSubmit}
          >
            <ArrowUp className="size-3.5" />
            <span className="sr-only">Start agent</span>
          </Button>
        )}
      </div>

      {/* Both pickers are disabled in flight for the same reason the textarea
          is: the run already has its model and its mode snapshotted on its
          row, so changing either mid-run would show a setting the run is not
          using. `min-w-0` on each so they truncate instead of overflowing the
          sidebar at its 200px minimum. */}
      <div className="flex items-center gap-1">
        <AgentInlinePicker
          ariaLabel="Agent model"
          value={model}
          options={MODELS}
          disabled={inFlight}
          onChange={onModelChange}
        />
        <AgentInlinePicker
          ariaLabel="Agent edit mode"
          value={mode}
          options={MODES}
          disabled={inFlight}
          onChange={onModeChange}
        />
      </div>
    </div>
  );
}
