"use client";

import { useEffect, useRef, useState } from "react";
import { MessageSquarePlus, Sparkles } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import { SidebarHeader } from "@/components/editor-sidebar/sidebar-header";
import {
  activityLine,
  holdsActiveSlot,
  isInFlight,
  useAgentHook,
  type AgentTaskStatus,
} from "@/app/project/[id]/use-agent-hook";
import { AgentConversationPicker } from "./agent-conversation-picker";
import { AgentPromptForm } from "./agent-prompt-form";
import { AgentReview } from "./agent-review";
import { AgentThread } from "./agent-thread";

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
  const model = useAgentHook((state) => state.model);
  const task = useAgentHook((state) => state.task);
  const tasks = useAgentHook((state) => state.tasks);
  const conversations = useAgentHook((state) => state.conversations);
  const conversationId = useAgentHook((state) => state.conversationId);
  const steps = useAgentHook((state) => state.steps);
  const details = useAgentHook((state) => state.details);
  const files = useAgentHook((state) => state.files);
  const message = useAgentHook((state) => state.message);
  const busy = useAgentHook((state) => state.busy);

  const setPrompt = useAgentHook((state) => state.setPrompt);
  const setMode = useAgentHook((state) => state.setMode);
  const setModel = useAgentHook((state) => state.setModel);
  const submit = useAgentHook((state) => state.submit);
  const cancel = useAgentHook((state) => state.cancel);
  const accept = useAgentHook((state) => state.accept);
  const reject = useAgentHook((state) => state.reject);
  const undo = useAgentHook((state) => state.undo);
  const loadLatest = useAgentHook((state) => state.loadLatest);
  const loadConversations = useAgentHook((state) => state.loadConversations);
  const newChat = useAgentHook((state) => state.newChat);
  const openConversation = useAgentHook((state) => state.openConversation);
  const loadStepDetail = useAgentHook((state) => state.loadStepDetail);

  useEffect(() => {
    // Pick up a run already in flight, or one sitting in review: a reload
    // otherwise hides the diff until the sweeper auto-rejects it. Anything
    // settled is left for recents, which is what this also loads.
    void loadLatest(projectId);
    void loadConversations(projectId);
  }, [loadLatest, loadConversations, projectId]);

  const scrollRef = useRef<HTMLDivElement>(null);
  // Whether the user is reading the newest end of the thread. Scrolling up is
  // the one thing the panel must not fight: an auto-scroll that yanks someone
  // out of the exchange they went back to read is worse than none at all.
  const [atBottom, setAtBottom] = useState(true);

  useEffect(() => {
    const viewport = scrollRef.current?.querySelector<HTMLElement>(
      "[data-slot=scroll-area-viewport]"
    );
    if (!viewport) {
      return;
    }
    const onScroll = () => {
      const slack = viewport.scrollHeight - viewport.scrollTop - viewport.clientHeight;
      setAtBottom(slack < 48);
    };
    viewport.addEventListener("scroll", onScroll, { passive: true });
    return () => viewport.removeEventListener("scroll", onScroll);
  }, []);

  // Newest at the bottom as each step lands, on every render rather than on a
  // dependency list: a step's own text arriving is a content change the store
  // reports as the same `steps` reference.
  useEffect(() => {
    if (!atBottom) {
      return;
    }
    const viewport = scrollRef.current?.querySelector<HTMLElement>(
      "[data-slot=scroll-area-viewport]"
    );
    if (viewport) {
      viewport.scrollTop = viewport.scrollHeight;
    }
  });

  const inFlight = Boolean(task && isInFlight(task.status));
  const showReview = Boolean(task && (files.length > 0 || task.undo_available));

  // Nothing may move off a run that still holds the project's one slot: its
  // diff is the thing the user has to decide on, and a message sent while one
  // is unsettled is the server's 409 anyway.
  const unsettled = Boolean(task && holdsActiveSlot(task.status));

  // The thread, oldest message first. A one-off run belongs to no conversation
  // and is its own single-message thread, so the panel has one transcript
  // surface rather than a threaded one and an unthreaded one beside it.
  //
  // Straight off `tasks`, which every poll writes through: mapping the open
  // run over a list fetched once only kept THAT row current, and the message
  // above it then showed its creation-time self for ever.
  const messages =
    conversationId === null
      ? task
        ? [task]
        : []
      : tasks.filter((row) => row.conversation_id === conversationId).reverse();

  // What the run is doing right now, derived from what the poll already
  // brought back. Null the moment nothing is in flight.
  const activity = activityLine(task, (task && steps[task.id]) || []);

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

      {/* Above the scroll area, not in it: reaching the thread you were last
          in should not mean scrolling a long transcript to the top first. */}
      {conversations.length > 0 ? (
        <div className="flex items-center gap-1 border-b border-border px-2 py-1.5">
          <AgentConversationPicker
            conversations={conversations}
            currentId={conversationId}
            disabled={unsettled}
            onSelect={(id) => void openConversation(projectId, id)}
          />
          <Button
            size="xs"
            variant="ghost"
            className="shrink-0 text-muted-foreground"
            disabled={unsettled}
            onClick={newChat}
          >
            <MessageSquarePlus className="size-3" />
            New chat
          </Button>
        </div>
      ) : null}

      {/* The thread scrolls, the composer stays pinned below it: a follow-up is
          always one click away, however long the conversation gets. */}
      <ScrollArea ref={scrollRef} className="min-h-0 flex-1">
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

          {messages.length > 0 ? (
            <AgentThread
              messages={messages}
              steps={steps}
              details={details}
              activity={activity}
              onExpand={(taskId, seq) => void loadStepDetail(projectId, taskId, seq)}
            />
          ) : null}

          {task ? (
            <>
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

              {/* Under the turn it belongs to, because that turn is now the
                  last of a thread rather than the only thing on screen. */}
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
        model={model}
        inFlight={inFlight}
        disabled={busy}
        onPromptChange={setPrompt}
        onModeChange={setMode}
        onModelChange={setModel}
        onSubmit={() => void submit(projectId)}
        onCancel={() => void cancel(projectId)}
      />
    </aside>
  );
}
