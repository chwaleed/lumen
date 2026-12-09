"use client";

import { create } from "zustand";
import { requestApi } from "@/lib/http/client";
import { useProjectEditorHook } from "./use-project-editor-hook";

/**
 * Agent state for the project route.
 *
 * Its own store, beside `use-compile-hook`: a run has its own lifecycle
 * (submit, poll, review, accept) that the editor's tab state has no part in.
 * It **polls**, exactly as compiles already do -- design.md §11 is explicit
 * that streaming the transcript is a later change at one call site.
 *
 * It touches the editor store in exactly ONE place, and the exception is the
 * point: accept and undo rewrite files underneath an editor that loaded its
 * copy when the project opened, so `applyReview` asks it to re-read them.
 * Leaving the two stores fully independent is what made an accepted edit
 * invisible in the open document.
 */

export type AgentMode = "review" | "auto";

/**
 * Which model answers one message.
 *
 * Mirrors `ModelName` in `backend/src/agent/catalog.py`, which is the table
 * that decides what each model costs and which optional request fields it
 * accepts. A value not in that table is a 422 at submit, so this union is the
 * same three strings -- spelled out rather than fetched, because the catalog
 * has no HTTP route and a picker that cannot render until a request lands is
 * worse than one that ships the list it was built against.
 */
export type AgentModel = "claude-opus-5" | "claude-sonnet-5" | "claude-haiku-4-5";

export type AgentTaskStatus =
  | "queued"
  | "running"
  | "awaiting_review"
  | "completed"
  | "rejected"
  | "failed"
  | "cancelled";

/** The statuses that still hold the project's one active slot. */
const ACTIVE: AgentTaskStatus[] = ["queued", "running", "awaiting_review"];

/** While a run is in one of these, more steps are still coming. */
const IN_FLIGHT: AgentTaskStatus[] = ["queued", "running"];

export function isInFlight(status: AgentTaskStatus) {
  return IN_FLIGHT.includes(status);
}

/**
 * Whether this run still holds the project's one active slot.
 *
 * The panel needs it to keep New chat and the recents list from moving off a
 * run the user has to settle first -- a message sent while one is unsettled is
 * the server's 409, and the point of threading is more turns, not more
 * concurrency.
 */
export function holdsActiveSlot(status: AgentTaskStatus) {
  return ACTIVE.includes(status);
}

/**
 * One thread, as the recents list renders it.
 *
 * `updated_at` is what the list is ordered by, server side: the thread a user
 * wants to carry on from is the one they last sent a message to, not the newest
 * one they started.
 */
export type AgentConversation = {
  id: number;
  title: string | null;
  created_at: string;
  updated_at: string;
};

/** The column's width, so an over-long first prompt is a title and not a 422. */
const CONVERSATION_TITLE_MAX = 200;

export type AgentTask = {
  id: number;
  status: AgentTaskStatus;
  mode: AgentMode;
  // The model this run actually used, echoed back by the server. Read off the
  // ROW and not off the picker: the picker moves between messages, so a
  // thread holds messages of several models at once.
  model: AgentModel;
  prompt: string;
  // The thread this run is a message in, or null for a one-off seeded from its
  // prompt alone. The panel groups a conversation's transcript by it.
  conversation_id: number | null;
  iterations_used: number;
  max_iterations: number;
  compiles_used: number;
  max_compiles: number;
  tokens_used: number;
  max_tokens: number;
  // The server's judgement that this run has spent a large share of its own
  // budget. A bool and not the share: the API deliberately never sends a
  // figure a user could read as a price.
  costly: boolean;
  halt_reason: string | null;
  summary: string | null;
  review_expires_at: string | null;
  undo_available: boolean;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
};

/**
 * One transcript row, as the polled list ships it.
 *
 * `tool_input`/`tool_output` are deliberately absent -- they hold truncated
 * file bodies, and the list is polled every second. `summary` is the
 * server-derived one-liner a collapsed tool row shows ("main.tex · 1
 * replacement"); the payload itself comes from the per-step detail route when
 * a user opens that row.
 */
export type AgentStep = {
  seq: number;
  node: string;
  iteration: number;
  tool_name: string | null;
  summary: string | null;
  message: string | null;
  error: string | null;
  duration_ms: number | null;
  created_at: string;
};

/**
 * One step in full, fetched only when its row is expanded.
 *
 * `payload_pruned` is why this is not just two nullable fields: the retention
 * sweep NULLs the payloads of a finished run and keeps the row, so without the
 * flag "never had a payload" and "payload is gone" both render as an empty box.
 */
export type AgentStepDetail = {
  tool_input: unknown;
  tool_output: unknown;
  /** The step's own text, which is what a row with no payload has to show. */
  message: string | null;
  payload_pruned: boolean;
};

/**
 * What an expanded row knows about its payload.
 *
 * Three states, plus absent, because `null`-means-in-flight made "fetching"
 * and "never asked" the same value: a fetch abandoned by a run switch then
 * left a row on "Loading..." with nothing on the wire and no way to ask again,
 * since that same value was also the dedupe guard. A failure is a state of its
 * own for the same reason -- it has to be retryable.
 */
export type AgentStepDetailState =
  | { state: "loading" }
  | { state: "failed"; message: string }
  | { state: "ready"; detail: AgentStepDetail };

/**
 * The cache key for one step's payload.
 *
 * Qualified by the message, because `seq` restarts at 1 in every run: keyed by
 * seq alone, a thread showing two transcripts at once attaches one message's
 * payloads to the other's rows. This is what lets every message in a
 * conversation stay open instead of collapsing to a stub.
 */
export function detailKey(taskId: number, seq: number) {
  return `${taskId}:${seq}`;
}

/**
 * One assistant turn: its text, then every tool call it made.
 *
 * Grouped by `iteration`, because a single model turn can emit several tool
 * calls and they belong under one collapsed group rather than as a row each.
 */
export type AgentTurn = {
  /** The seq of the step that opened the turn -- a stable React key. */
  seq: number;
  iteration: number;
  node: string;
  message: string | null;
  error: string | null;
  duration_ms: number | null;
  calls: AgentStep[];
};

/**
 * Fold a flat transcript into chat turns.
 *
 * - `plan` (and anything else with text) starts a turn and is its message.
 * - every `tool` of that iteration joins that turn's collapsed group.
 * - `observe` is dropped: it carries iteration and token accounting, no text,
 *   so rendering it as a chat bubble would be a blank message per iteration.
 * - `finalise` closes the run and never adopts tool calls.
 */
export function groupSteps(steps: AgentStep[]): AgentTurn[] {
  const turns: AgentTurn[] = [];

  for (const step of steps) {
    if (step.node === "observe") {
      continue;
    }

    const open = turns.at(-1);
    const belongs = open && open.iteration === step.iteration && open.node !== "finalise";

    if (step.node === "tool" && belongs) {
      open.calls.push(step);
      continue;
    }

    turns.push({
      seq: step.seq,
      iteration: step.iteration,
      node: step.node,
      // A tool call with no plan step before it still needs a group to sit in,
      // so it opens a turn with no text of its own.
      message: step.node === "tool" ? null : step.message,
      error: step.node === "tool" ? null : step.error,
      duration_ms: step.duration_ms,
      calls: step.node === "tool" ? [step] : [],
    });
  }

  return turns;
}

export type AgentFileDiff = {
  path: string;
  op: "edit" | "create";
  status: "pending" | "applied" | "conflicted" | "rejected";
  preview_content: string | null;
  // The row's base moved, so accept would refuse it.
  conflicted: boolean;
  // Read-set drift: a warning, not a blocker. Accept stays enabled.
  drifted: boolean;
};

// A run takes minutes, not the ~36s a cold thesis build takes, so this starts
// slower than the compile backoff and tops out higher. Same shape though --
// quick while the first steps are landing, then back off.
// Exported so tests can shorten it; production never mutates it.
export const POLL_BACKOFF_MS = [800, 1200, 1800, 2500, 4000];

function pollDelay(attempt: number) {
  return POLL_BACKOFF_MS[Math.min(attempt, POLL_BACKOFF_MS.length - 1)];
}

/**
 * How long to keep polling before giving up on a run entirely.
 *
 * The ceilings in §6 bound a run well under this, and the Phase 4 sweeper
 * reclaims a stranded one -- but "should never happen" is how a spinner runs
 * for ever. The client's own backstop. Exported so tests can shorten it.
 */
export const POLL_DEADLINE_MS = { value: 30 * 60 * 1000 };

// A dropped request is not a failed run. Wi-Fi blips and dev servers restart.
const MAX_CONSECUTIVE_POLL_FAILURES = 4;

// One page is plenty: a run is capped at 25 iterations of a handful of steps.
const STEP_PAGE_SIZE = 200;


/** A step duration, short enough to sit at the end of a one-line summary. */
export function formatDuration(milliseconds: number | null) {
  if (milliseconds === null) {
    return "";
  }
  return milliseconds < 1000 ? `${milliseconds}ms` : `${(milliseconds / 1000).toFixed(1)}s`;
}

/**
 * How long a run may sit `queued` before the panel stops blaming the queue.
 *
 * Submit enqueues in well under a second, so a task still queued after this
 * almost always means no agent worker is running -- which, left to a spinner,
 * looks exactly like a model thinking hard. Exported so tests can shorten it.
 */
export const QUEUE_STALL_MS = { value: 10_000 };

/**
 * What the last tool call reads as while the next step is still coming.
 *
 * `{}` takes the first segment of the server's own step summary, which for the
 * file tools is the path ("main.tex · 1 replacement"). A tool with no summary
 * loses the placeholder rather than printing one.
 */
const TOOL_ACTIVITY: Record<string, string> = {
  read_file: "Reading {}",
  edit_file: "Editing {}",
  write_file: "Writing {}",
  list_files: "Listing the project files",
  outline: "Reading the outline",
  search: "Searching the project",
  locate: "Finding where to edit",
  compile: "Compiling",
  read_log: "Reading the compile log",
};

/**
 * Why a run stopped, as the thread should say it.
 *
 * `halt_reason` is a MACHINE string -- "max_iterations: stopped after 25
 * iterations without finishing." The prefix exists so the panel can branch
 * without parsing prose (design.md's own words), and printing it raw leaks an
 * internal token into a sentence a person reads.
 *
 * `tone: "error"` is for a run the user did not ask to end. Cancelling is the
 * one halt they chose, so colouring it red would be the panel telling someone
 * off for pressing their own button.
 */
export type HaltNotice = {
  label: string;
  detail: string | null;
  tone: "error" | "muted";
};

const HALT_LABELS: Record<string, string> = {
  max_iterations: "Iteration limit reached",
  max_compiles: "Compile limit reached",
  max_tokens: "Token limit reached",
  deadline: "Time limit reached",
  step_budget: "Step limit reached",
  stall: "Stopped making progress",
  refusal: "The agent declined this request",
  error: "Something went wrong",
  worker: "The run could not be started",
  cancelled: "You stopped this run",
};

export function haltNotice(haltReason: string | null): HaltNotice | null {
  if (!haltReason) {
    return null;
  }

  const split = haltReason.indexOf(":");
  const prefix = split === -1 ? "" : haltReason.slice(0, split);
  const rest = split === -1 ? haltReason : haltReason.slice(split + 1).trim();
  const label = HALT_LABELS[prefix];

  if (!label) {
    // An unknown prefix is a halt the panel has not been taught yet. Showing
    // the whole string is the honest fallback -- a run that ended for a reason
    // we cannot name must not look like one that ended cleanly.
    return { label: "Stopped early", detail: haltReason, tone: "error" };
  }

  return {
    label,
    // The prose after the prefix carries the figure ("after 25 iterations"),
    // which is the part worth keeping once the label says what happened.
    detail: rest || null,
    tone: prefix === "cancelled" ? "muted" : "error",
  };
}

/**
 * The one quiet line at the foot of a live thread, or null.
 *
 * Null for anything not in flight, which is the whole contract: a "Thinking..."
 * left over on a finished run is worse than no indicator at all. Everything it
 * says is already polled -- the status, and the last step's node, tool and
 * summary -- so it needs no clock of its own beyond `now`, and no figure a user
 * could read as a price.
 */
export function activityLine(
  task: AgentTask | null,
  steps: AgentStep[],
  now = Date.now()
): string | null {
  if (!task || !isInFlight(task.status)) {
    return null;
  }

  const last = steps.at(-1);

  if (!last) {
    // Nothing has happened yet. Past the stall window that means the queue has
    // nobody draining it, and saying so beats a spinner that never resolves.
    return now - Date.parse(task.created_at) > QUEUE_STALL_MS.value
      ? "Still waiting for a worker to pick this up."
      : "Waiting to start...";
  }

  if (last.node === "finalise") {
    return "Finishing up...";
  }

  if (last.node !== "tool") {
    // `plan` and `observe` both mean the model has the floor.
    return "Thinking...";
  }

  const template =
    TOOL_ACTIVITY[last.tool_name ?? ""] ??
    (last.tool_name ? `Running ${last.tool_name}` : "Working");
  const what = last.summary?.split(" · ")[0];
  return `${template.replace(" {}", what ? ` ${what}` : "")}...`;
}

type AgentState = {
  prompt: string;
  mode: AgentMode;
  // Which model the NEXT message goes to. Per message, not per thread: a
  // follow-up question is often worth a cheaper model than the work that
  // prompted it, and the server stores the choice on each run's own row.
  model: AgentModel;
  task: AgentTask | null;
  // This project's runs, newest first. Every message of every thread: the open
  // conversation's transcript is these filtered by `conversationId`, which is
  // why reopening a thread costs no request of its own.
  tasks: AgentTask[];
  // This project's threads, most recently used first -- the recents list.
  conversations: AgentConversation[];
  // The thread the composer sends into. Null is a fresh chat: the next message
  // starts a conversation rather than continuing one.
  conversationId: number | null;
  // Every loaded transcript, keyed by the message it belongs to. A thread shows
  // all of its messages in full, so one flat array cannot hold them: the panel
  // reads `steps[message.id]` per message, and a follow-up appends its own
  // entry instead of wiping the one above it.
  steps: Record<number, AgentStep[] | undefined>;
  // Expanded tool calls, keyed by `detailKey(taskId, seq)`. Absent means nobody
  // has asked yet, which is what makes the fetch safe to drive from "this row
  // is open and has no payload" rather than from the toggle that opened it.
  details: Record<string, AgentStepDetailState | undefined>;
  files: AgentFileDiff[];
  // Whatever the server last said went wrong: a 409 for an active run, a 429
  // over the daily cap, a refused accept.
  message: string | null;
  busy: boolean;
  setPrompt: (prompt: string) => void;
  setMode: (mode: AgentMode) => void;
  setModel: (model: AgentModel) => void;
  submit: (projectId: string) => Promise<void>;
  resume: (projectId: string, taskId: number) => Promise<void>;
  loadLatest: (projectId: string) => Promise<void>;
  loadConversations: (projectId: string) => Promise<void>;
  newChat: () => void;
  openConversation: (projectId: string, conversationId: number) => Promise<void>;
  loadStepDetail: (projectId: string, taskId: number, seq: number) => Promise<void>;
  loadDiff: (projectId: string) => Promise<void>;
  cancel: (projectId: string) => Promise<void>;
  accept: (projectId: string, paths?: string[]) => Promise<void>;
  reject: (projectId: string, paths?: string[]) => Promise<void>;
  undo: (projectId: string) => Promise<void>;
  reset: () => void;
};

const INITIAL = {
  prompt: "",
  // Review, not auto: an agent that silently rewrites a thesis is not a good
  // first impression (design.md §12).
  mode: "review" as AgentMode,
  // The capable one by default. A picker's default is what most messages
  // actually run on, and quietly starting people on the cheapest model would
  // make the agent look worse than it is; trading down is the user's call.
  // Kept in step with `DEFAULT_MODEL` in the backend catalog.
  model: "claude-opus-5" as AgentModel,
  task: null,
  tasks: [],
  conversations: [],
  conversationId: null,
  steps: {},
  details: {},
  files: [],
  message: null,
  busy: false,
};

function tasksPath(projectId: string) {
  return `/api/projects/${projectId}/agent/tasks`;
}

function conversationsPath(projectId: string) {
  return `/api/projects/${projectId}/agent/conversations`;
}

export const useAgentHook = create<AgentState>()((set, get) => ({
  ...INITIAL,

  setPrompt: (prompt) => set({ prompt }),
  setMode: (mode) => set({ mode }),
  setModel: (model) => set({ model }),

  submit: async (projectId) => {
    const prompt = get().prompt.trim();
    const current = get().task;

    if (prompt.length === 0 || get().busy) {
      return;
    }
    // The server enforces this with a partial unique index and answers 409;
    // not sending the request keeps the panel from flashing an error it
    // already knows the answer to.
    if (current && ACTIVE.includes(current.status)) {
      return;
    }

    // A follow-up APPENDS. Only `files` goes, because the review queue belongs
    // to the message being replaced as the open one; every transcript stays
    // exactly where it was, keyed by the message that produced it, so the
    // exchange above this one keeps rendering in full.
    set({ busy: true, message: null, files: [] });

    const conversationId = await ensureConversation(projectId, prompt, set, get);
    if (conversationId === null) {
      return;
    }

    const { payload } = await requestApi<AgentTask>(tasksPath(projectId), {
      method: "POST",
      // Continuing a thread is this field and not a route of its own, so the
      // active-run 409 and the budget 429 keep being enforced in one place.
      body: {
        prompt,
        mode: get().mode,
        model: get().model,
        conversation_id: conversationId,
      },
    });

    if (!payload.success || !payload.data) {
      set({ busy: false, message: payload.message ?? "Could not start the agent." });
      return;
    }

    // Prepended rather than re-listed: `loadLatest` leaves a run started in
    // this tab alone, so this is what keeps the picker's history current.
    set({
      busy: false,
      prompt: "",
      task: payload.data,
      tasks: [payload.data, ...get().tasks],
    });
    await get().resume(projectId, payload.data.id);
  },

  /**
   * Poll a run that is already going until it stops needing to be watched.
   *
   * Shared by `submit` and `loadLatest`, so a run picked up after a reload
   * gets the same deadline and the same tolerance for a dropped request as
   * one started in this tab.
   */
  resume: async (projectId, taskId) => {
    const deadline = Date.now() + POLL_DEADLINE_MS.value;
    let consecutiveFailures = 0;

    for (let attempt = 0; ; attempt += 1) {
      await new Promise((resolve) => setTimeout(resolve, pollDelay(attempt)));

      // A newer run started, or the panel was reset: stop polling this one.
      if (get().task?.id !== taskId) {
        return;
      }

      if (Date.now() > deadline) {
        set({
          message:
            "Stopped watching this run. It may still be going -- reload the page " +
            "to pick it up again.",
        });
        return;
      }

      const poll = await requestApi<AgentTask>(`${tasksPath(projectId)}/${taskId}`);

      if (!poll.payload.success || !poll.payload.data) {
        consecutiveFailures += 1;
        // A 404 means the run is gone for good; retrying cannot help.
        if (poll.status === 404 || consecutiveFailures >= MAX_CONSECUTIVE_POLL_FAILURES) {
          set({
            message:
              poll.payload.message ?? "Lost contact with the agent while watching this run.",
          });
          return;
        }
        continue;
      }

      consecutiveFailures = 0;
      const task = poll.payload.data;

      // Checked again after the request, not only before it: the picker can
      // switch runs while a poll is on the wire, and writing this one back
      // then swaps the transcript under the user and orphans every payload
      // fetch the run they chose has in flight.
      if (get().task?.id !== taskId) {
        return;
      }

      writeTask(task, set, get);
      await fetchNewSteps(projectId, taskId, set, get);

      if (!isInFlight(task.status)) {
        if (task.status === "awaiting_review") {
          await get().loadDiff(projectId);
        }
        return;
      }
    }
  },

  /**
   * Pick up this project's most recent run when the editor opens.
   *
   * A reload used to forget it entirely, which for an `awaiting_review` task
   * means the diff is invisible until the sweeper auto-rejects it.
   */
  loadLatest: async (projectId) => {
    if (get().task !== null) {
      return;
    }

    const { payload } = await requestApi<AgentTask[]>(tasksPath(projectId));
    const tasks = payload.data ?? [];
    const task = tasks[0];

    if (!payload.success || !task) {
      return;
    }

    // The whole list, not just the newest: every thread's messages come from
    // here, so this is what makes reopening a conversation free.
    set({ tasks });

    // Only a run that still holds the active slot is opened for you. Arriving
    // at a project is otherwise a fresh composer and the recents list, because
    // the last thing you asked for is rarely the next thing you want to see --
    // but a run still going, and above all one sitting in review, has to be
    // visible or its diff stays hidden until the sweeper auto-rejects it.
    if (holdsActiveSlot(task.status)) {
      await openTask(projectId, task, set, get);
    }
  },

  /** This project's threads, for the recents list. */
  loadConversations: async (projectId) => {
    const { payload } = await requestApi<AgentConversation[]>(conversationsPath(projectId));
    if (payload.success && payload.data) {
      set({ conversations: payload.data });
    }
  },

  /**
   * Back to an empty composer, with no thread to continue.
   *
   * Local only: the conversation itself is created by the first message, so a
   * New chat nobody sends to leaves nothing behind. The loaded transcripts are
   * kept -- they are a cache keyed by message, nothing renders them while no
   * thread is open, and keeping them makes reopening this one from recents
   * cost no request at all.
   */
  newChat: () =>
    set({
      conversationId: null,
      task: null,
      files: [],
      prompt: "",
      message: null,
    }),

  /**
   * Reopen a thread and carry on from it.
   *
   * Its messages are already held -- `tasks` is every run of the project -- so
   * this costs nothing for the thread itself and one request per message whose
   * transcript is not already cached. An empty thread is a valid state: a
   * conversation whose only run was pruned still opens, as a composer pointed
   * at it.
   */
  openConversation: async (projectId, conversationId) => {
    const latest = get().tasks.find((row) => row.conversation_id === conversationId);

    set({ conversationId, task: null, files: [], message: null });

    if (latest) {
      await openTask(projectId, latest, set, get);
    }
  },

  /**
   * Fetch one step's payload, idempotently.
   *
   * Called whenever a tool row is open and holds no payload, never on a poll:
   * the payload is the expensive half of a step and most rows are never
   * opened. A payload in flight or already held is a no-op, so the caller may
   * ask as often as it likes -- a failed one, deliberately, is not: that is
   * the retry.
   *
   * Takes the message rather than reading the open one, because every message
   * in the thread renders its own tool rows and any of them may be expanded.
   */
  loadStepDetail: async (projectId, taskId, seq) => {
    const key = detailKey(taskId, seq);
    const held = get().details[key];
    if (held?.state === "loading" || held?.state === "ready") {
      return;
    }

    set({ details: { ...get().details, [key]: { state: "loading" } } });

    const { payload } = await requestApi<AgentStepDetail>(
      `${tasksPath(projectId)}/${taskId}/steps/${seq}`
    );

    set({
      details: {
        ...get().details,
        [key]: payload.data
          ? { state: "ready", detail: payload.data }
          : // A failed fetch is neither a pruned payload nor a step that never
            // had one. Both of those are facts about the run; this is a fact
            // about the request, and the row offers to try again.
            { state: "failed", message: payload.message ?? "Could not load this step." },
      },
    });
  },

  loadDiff: async (projectId) => {
    const task = get().task;
    if (!task) {
      return;
    }

    const { payload } = await requestApi<{ files: AgentFileDiff[] }>(
      `${tasksPath(projectId)}/${task.id}/diff`
    );
    set({ files: payload.data?.files ?? [] });
  },

  cancel: async (projectId) => {
    const task = get().task;
    if (!task) {
      return;
    }

    const { payload } = await requestApi<AgentTask>(
      `${tasksPath(projectId)}/${task.id}/cancel`,
      { method: "POST" }
    );

    set({ message: payload.success ? null : payload.message });
    if (payload.data) {
      writeTask(payload.data, set, get);
    }
  },

  accept: (projectId, paths) => applyReview(projectId, "accept", paths, set, get),
  reject: (projectId, paths) => applyReview(projectId, "reject", paths, set, get),
  undo: (projectId) => applyReview(projectId, "undo", undefined, set, get),

  reset: () => set(INITIAL),
}));

type SetState = (partial: Partial<AgentState>) => void;
type GetState = () => AgentState;

/**
 * Write a run back, in the open slot AND in the list the thread renders from.
 *
 * Both, because a poll that only updated `task` left every other message of
 * the conversation showing the row as it was when it was created: no summary,
 * no halt reason, and a status stuck on whatever it had at the time. That was
 * invisible while only the newest message rendered in full.
 */
function writeTask(task: AgentTask, set: SetState, get: GetState) {
  set({
    task,
    tasks: get().tasks.map((row) => (row.id === task.id ? task : row)),
  });
}

/**
 * The thread this message goes into, starting one if the composer is fresh.
 *
 * Created on the first message rather than when New chat is pressed, for two
 * reasons: a button that POSTs would leave an untitled empty thread in recents
 * every time somebody opened a composer and thought better of it, and the first
 * prompt is the only thing there is to name the thread after.
 *
 * Returns null when the thread could not be started, having already written the
 * reason to `message` -- a submit cannot continue without one.
 */
async function ensureConversation(
  projectId: string,
  prompt: string,
  set: SetState,
  get: GetState
): Promise<number | null> {
  const open = get().conversationId;
  if (open !== null) {
    return open;
  }

  const { payload } = await requestApi<AgentConversation>(conversationsPath(projectId), {
    method: "POST",
    body: { title: prompt.slice(0, CONVERSATION_TITLE_MAX) },
  });

  if (!payload.success || !payload.data) {
    set({ busy: false, message: payload.message ?? "Could not start a new chat." });
    return null;
  }

  // Prepended rather than re-listed: the server orders recents by last use and
  // a brand new thread has just been used.
  set({
    conversationId: payload.data.id,
    conversations: [payload.data, ...get().conversations],
  });
  return payload.data.id;
}

/**
 * Open a message: the whole thread it sits in, its diff, and its polling.
 *
 * Shared by `loadLatest` and `openConversation`, so a thread reopened from
 * recents lands in exactly the state a freshly loaded one does. The transcript
 * cache is NOT cleared any more -- it is keyed by message, so the exchange
 * above this one stays rendered rather than collapsing to a stub.
 */
async function openTask(projectId: string, task: AgentTask, set: SetState, get: GetState) {
  set({
    task,
    // The run carries its own thread, so opening a message is also what puts
    // the composer back in the conversation that message belongs to. A one-off
    // run has none, and opening it correctly leaves the composer threadless.
    conversationId: task.conversation_id,
    files: [],
    message: null,
    mode: task.mode,
    // The model follows the same rule as the mode: reopening a message puts
    // the composer back in the state that message was sent in, so a follow-up
    // continues on the model the thread was last using rather than silently
    // jumping back to the default -- which, mid-thread, would also drop the
    // prompt cache the previous turns had built up.
    model: task.model,
  });
  await loadThreadSteps(projectId, task, set, get);

  if (isInFlight(task.status)) {
    await get().resume(projectId, task.id);
    return;
  }
  if (task.status === "awaiting_review") {
    await get().loadDiff(projectId);
  }
}

/**
 * Every message of the open thread, so the default state is the full exchange.
 *
 * The open message first and then the rest, because that is the one the user
 * is waiting on; the history behind it fills in after. Messages whose
 * transcript is already held are skipped entirely -- settled ones can never
 * grow, and the open one pages from where it left off.
 */
async function loadThreadSteps(
  projectId: string,
  task: AgentTask,
  set: SetState,
  get: GetState
) {
  const siblings =
    task.conversation_id === null
      ? []
      : get().tasks.filter(
          (row) => row.conversation_id === task.conversation_id && row.id !== task.id
        );

  await fetchNewSteps(projectId, task.id, set, get);
  await Promise.all(
    siblings
      .filter((row) => get().steps[row.id] === undefined)
      .map((row) => fetchNewSteps(projectId, row.id, set, get))
  );
}

/**
 * Fetch only the steps this client has not seen, for one message.
 *
 * The transcript is append-only, so paging from what is already held keeps
 * every poll after the first one small -- which matters because a long run's
 * transcript is the biggest thing on the wire. Writing it under the message's
 * own id is what makes this safe to run for several messages at once.
 */
async function fetchNewSteps(
  projectId: string,
  taskId: number,
  set: SetState,
  get: GetState
) {
  const offset = get().steps[taskId]?.length ?? 0;
  const { payload } = await requestApi<{ steps: AgentStep[]; total: number }>(
    `${tasksPath(projectId)}/${taskId}/steps?limit=${STEP_PAGE_SIZE}&offset=${offset}`
  );

  const incoming = payload.data?.steps;
  if (!payload.success || !incoming?.length) {
    return;
  }

  // Deduplicated by seq, not trusted to be new. `offset` is read before the
  // request and appended after it, so two overlapping fetches both page from
  // the same offset and both append the same rows -- which is every step
  // rendered twice. Strict mode's double effect does it on the first paint in
  // dev, and a poll that overruns its interval does it in production.
  const held = get().steps[taskId] ?? [];
  const seen = new Set(held.map((step) => step.seq));
  const fresh = incoming.filter((step) => !seen.has(step.seq));

  if (fresh.length) {
    set({ steps: { ...get().steps, [taskId]: [...held, ...fresh] } });
  }
}

/**
 * Accept, reject and undo, which differ only in the path they POST to.
 *
 * All three change both the task (status, `undo_available`) and the per-file
 * statuses, so all three re-read both rather than guessing the new state.
 */
async function applyReview(
  projectId: string,
  action: "accept" | "reject" | "undo",
  paths: string[] | undefined,
  set: SetState,
  get: GetState
) {
  const task = get().task;
  if (!task || get().busy) {
    return;
  }

  set({ busy: true, message: null });

  const { payload } = await requestApi<unknown>(
    `${tasksPath(projectId)}/${task.id}/${action}`,
    { method: "POST", body: paths ? { paths } : {} }
  );

  if (!payload.success) {
    set({ busy: false, message: payload.message ?? `Could not ${action} these changes.` });
    return;
  }

  // Accept and undo both rewrite files on the server, and the editor is still
  // holding what it loaded when the project opened. Without this the change
  // lands in the database and the open document silently keeps the old text --
  // and worse, the next save would write that old text back over it.
  //
  // `reject` is excluded because it stages nothing: the project's files are
  // byte-identical before and after, so there is nothing to re-read.
  if (action !== "reject") {
    await useProjectEditorHook.getState().syncFilesFromServer();
  }

  // No success message: the per-file statuses in the refreshed diff already
  // say what happened, and `message` is rendered as something that went wrong.
  const refreshed = await requestApi<AgentTask>(`${tasksPath(projectId)}/${task.id}`);
  set({ busy: false });
  if (refreshed.payload.data) {
    writeTask(refreshed.payload.data, set, get);
  }
  await get().loadDiff(projectId);
}
