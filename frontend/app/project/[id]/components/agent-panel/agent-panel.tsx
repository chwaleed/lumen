"use client";

import { useEffect } from "react";
import { Sparkles } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { ScrollArea } from "@/components/ui/scroll-area";
import { SidebarHeader } from "@/components/editor-sidebar/sidebar-header";
import {
  isInFlight,
  useAgentHook,
  type AgentTaskStatus,
} from "@/app/project/[id]/use-agent-hook";
import { AgentMarkdown } from "./agent-markdown";
import { AgentPromptForm } from "./agent-prompt-form";
import { AgentReview } from "./agent-review";
import { AgentRunPicker } from "./agent-run-picker";
import { AgentTotals } from "./agent-totals";
import { AgentTranscript } from "./agent-transcript";

type AgentPanelProps = {
  projectId: string;
  /** Closes the sidebar this panel lives in. */
  onClose: () => void;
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

export function AgentPanel({ projectId, onClose }: AgentPanelProps) {
  const prompt = useAgentHook((state) => state.prompt);
  const mode = useAgentHook((state) => state.mode);
  const task = useAgentHook((state) => state.task);
  const tasks = useAgentHook((state) => state.tasks);
  const steps = useAgentHook((state) => state.steps);
  const details = useAgentHook((state) => state.details);
  const files = useAgentHook((state) => state.files);
  const message = useAgentHook((state) => state.message);
  const busy = useAgentHook((state) => state.busy);

  const setPrompt = useAgentHook((state) => state.setPrompt);
  const setMode = useAgentHook((state) => state.setMode);
  const submit = useAgentHook((state) => state.submit);
  const cancel = useAgentHook((state) => state.cancel);
  const accept = useAgentHook((state) => state.accept);
  const reject = useAgentHook((state) => state.reject);
  const undo = useAgentHook((state) => state.undo);
  const loadLatest = useAgentHook((state) => state.loadLatest);
  const select = useAgentHook((state) => state.select);
  const loadStepDetail = useAgentHook((state) => state.loadStepDetail);

  useEffect(() => {
    // Pick up a run already in flight, or one sitting in review: a reload
    // otherwise hides the diff until the sweeper auto-rejects it.
    void loadLatest(projectId);
  }, [loadLatest, projectId]);

  const inFlight = Boolean(task && isInFlight(task.status));
  const showReview = Boolean(task && (files.length > 0 || task.undo_available));

  return (
    <aside aria-label="Agent" className="flex h-full min-w-0 flex-col">
      {/* The sidebar owns the chrome, so this reuses its header rather than
          stacking a second one inside the tab. */}
      <SidebarHeader
        title={
          <div className="flex items-center gap-2">
            <Sparkles className="size-4 text-primary" />
            <h2 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
              Agent
            </h2>
            {task ? (
              <Badge variant={inFlight ? "default" : "secondary"}>
                {STATUS_LABELS[task.status]}
              </Badge>
            ) : null}
          </div>
        }
        onClose={onClose}
      />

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
              {/* The current run's own row carries the live status, which the
                  list fetched at load does not. */}
              <AgentRunPicker
                tasks={tasks.map((row) => (row.id === task.id ? task : row))}
                currentId={task.id}
                onSelect={(taskId) => void select(projectId, taskId)}
              />
              <AgentTotals task={task} />

              {/* Only while it is still running, because the only useful
                  response is to stop it -- after the fact this would be a
                  complaint about something already paid for.

                  No figure, by product decision: the server sends `costly`
                  and never a share, so there is nothing here to read as a
                  price. The sentence says what the user can act on. */}
              {inFlight && task.costly ? (
                <p className="text-xs text-muted-foreground">
                  This run is taking much more work than usual. Stop it if it
                  has gone the wrong way.
                </p>
              ) : null}

              <AgentTranscript
                prompt={task.prompt}
                steps={steps}
                details={details}
                onExpand={(seq) => void loadStepDetail(projectId, seq)}
              />

              {/* The run's ending, after the conversation it ends. Markdown
                  like every other thing the model writes: the summary is the
                  one paragraph a user actually reads. */}
              {task.summary ? <AgentMarkdown source={task.summary} /> : null}
              {task.halt_reason ? (
                <p className="text-xs text-muted-foreground">
                  Stopped early: {task.halt_reason}
                </p>
              ) : null}
            </>
          ) : null}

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
