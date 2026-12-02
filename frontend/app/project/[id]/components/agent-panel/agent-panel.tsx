"use client";

import { useEffect } from "react";
import { PanelRightClose, Sparkles } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  isInFlight,
  useAgentHook,
  type AgentTaskStatus,
} from "@/app/project/[id]/use-agent-hook";
import { AgentPromptForm } from "./agent-prompt-form";
import { AgentReview } from "./agent-review";
import { AgentStepList } from "./agent-step-list";
import { AgentTotals } from "./agent-totals";

type AgentPanelProps = {
  projectId: string;
};

const STATUS_LABELS: Record<AgentTaskStatus, string> = {
  queued: "Queued",
  running: "Running",
  awaiting_review: "Awaiting review",
  completed: "Completed",
  rejected: "Rejected",
  failed: "Failed",
  cancelled: "Cancelled",
};

export function AgentPanel({ projectId }: AgentPanelProps) {
  const panelOpen = useAgentHook((state) => state.panelOpen);
  const prompt = useAgentHook((state) => state.prompt);
  const mode = useAgentHook((state) => state.mode);
  const task = useAgentHook((state) => state.task);
  const steps = useAgentHook((state) => state.steps);
  const files = useAgentHook((state) => state.files);
  const message = useAgentHook((state) => state.message);
  const busy = useAgentHook((state) => state.busy);

  const setPanelOpen = useAgentHook((state) => state.setPanelOpen);
  const setPrompt = useAgentHook((state) => state.setPrompt);
  const setMode = useAgentHook((state) => state.setMode);
  const submit = useAgentHook((state) => state.submit);
  const cancel = useAgentHook((state) => state.cancel);
  const accept = useAgentHook((state) => state.accept);
  const reject = useAgentHook((state) => state.reject);
  const undo = useAgentHook((state) => state.undo);
  const loadLatest = useAgentHook((state) => state.loadLatest);

  useEffect(() => {
    // Pick up a run already in flight, or one sitting in review: a reload
    // otherwise hides the diff until the sweeper auto-rejects it.
    void loadLatest(projectId);
  }, [loadLatest, projectId]);

  if (!panelOpen) {
    return (
      <div className="hidden w-10 shrink-0 flex-col items-center border-l border-border bg-muted/20 py-3 md:flex">
        <Button
          variant={task && isInFlight(task.status) ? "secondary" : "ghost"}
          size="icon-sm"
          aria-label="Open the agent panel"
          onClick={() => setPanelOpen(true)}
        >
          <Sparkles className="size-4" />
        </Button>
      </div>
    );
  }

  const inFlight = Boolean(task && isInFlight(task.status));
  const showReview = Boolean(task && (files.length > 0 || task.undo_available));

  return (
    <aside
      aria-label="Agent"
      className="flex w-full max-w-[400px] shrink-0 flex-col border-l border-border bg-background md:w-[360px]"
    >
      <header className="flex h-10 shrink-0 items-center gap-2 border-b border-border px-3">
        <Sparkles className="size-4 text-primary" />
        <h2 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
          Agent
        </h2>
        {task ? (
          <Badge variant={inFlight ? "default" : "secondary"}>
            {STATUS_LABELS[task.status]}
          </Badge>
        ) : null}
        <Button
          variant="ghost"
          size="icon-xs"
          className="ml-auto"
          aria-label="Close the agent panel"
          onClick={() => setPanelOpen(false)}
        >
          <PanelRightClose className="size-4" />
        </Button>
      </header>

      <ScrollArea className="min-h-0 flex-1">
        <div className="space-y-3 p-3">
          {message ? (
            <p
              role="alert"
              className="rounded-lg border border-destructive/40 bg-destructive/10 px-2 py-1.5 text-xs text-destructive"
            >
              {message}
            </p>
          ) : null}

          {!task ? (
            <p className="text-xs text-muted-foreground">
              Ask the agent to change this project. In review mode it shows you a diff
              before anything is written.
            </p>
          ) : null}

          {task ? (
            <>
              <p className="text-xs text-foreground">{task.prompt}</p>
              <AgentTotals task={task} />
              {task.summary ? (
                <p className="text-xs text-muted-foreground">{task.summary}</p>
              ) : null}
              {task.halt_reason ? (
                <p className="text-xs text-muted-foreground">
                  Stopped early: {task.halt_reason}
                </p>
              ) : null}
            </>
          ) : null}

          <AgentStepList steps={steps} />

          {showReview && task ? (
            <AgentReview
              task={task}
              files={files}
              disabled={busy}
              onAccept={(paths) => void accept(projectId, paths)}
              onReject={(paths) => void reject(projectId, paths)}
              onUndo={() => void undo(projectId)}
            />
          ) : null}
        </div>
      </ScrollArea>

      <AgentPromptForm
        prompt={prompt}
        mode={mode}
        inFlight={inFlight}
        disabled={busy}
        onPromptChange={setPrompt}
        onModeChange={setMode}
        onSubmit={() => void submit(projectId)}
        onCancel={() => void cancel(projectId)}
      />
    </aside>
  );
}
