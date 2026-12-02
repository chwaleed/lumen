"use client";

import { ArrowUp, Square } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import type { AgentMode } from "@/app/project/[id]/use-agent-hook";

type AgentPromptFormProps = {
  prompt: string;
  mode: AgentMode;
  // True while the run is queued or running: submit becomes cancel.
  inFlight: boolean;
  disabled: boolean;
  onPromptChange: (prompt: string) => void;
  onModeChange: (mode: AgentMode) => void;
  onSubmit: () => void;
  onCancel: () => void;
};

const MODES: { value: AgentMode; label: string; hint: string }[] = [
  { value: "review", label: "Review", hint: "Show me the diff before anything is written" },
  { value: "auto", label: "Auto", hint: "Apply the changes without asking" },
];

export function AgentPromptForm({
  prompt,
  mode,
  inFlight,
  disabled,
  onPromptChange,
  onModeChange,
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

      <div
        role="group"
        aria-label="Agent mode"
        className="flex items-center gap-1 rounded-lg bg-muted p-0.5"
      >
        {MODES.map((option) => (
          <Button
            key={option.value}
            size="xs"
            variant={mode === option.value ? "secondary" : "ghost"}
            aria-pressed={mode === option.value}
            title={option.hint}
            className="flex-1"
            disabled={inFlight}
            onClick={() => onModeChange(option.value)}
          >
            {option.label}
          </Button>
        ))}
      </div>
    </div>
  );
}
