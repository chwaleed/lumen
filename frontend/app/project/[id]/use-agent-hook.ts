"use client";

import { create } from "zustand";
import { requestApi } from "@/lib/http/client";

/**
 * Agent state for the project route.
 *
 * Its own store, beside `use-compile-hook`: a run has its own lifecycle
 * (submit, poll, review, accept) and nothing in it needs the editor's file or
 * tab state. It **polls**, exactly as compiles already do -- design.md §11 is
 * explicit that streaming the transcript is a later change at one call site.
 */

export type AgentMode = "review" | "auto";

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

export type AgentTask = {
  id: number;
  status: AgentTaskStatus;
  mode: AgentMode;
  prompt: string;
  iterations_used: number;
  max_iterations: number;
  compiles_used: number;
  max_compiles: number;
  tokens_used: number;
  max_tokens: number;
  cost_microdollars: number;
  halt_reason: string | null;
  summary: string | null;
  review_expires_at: string | null;
  undo_available: boolean;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
};

/**
 * One transcript row.
 *
 * `tool_input`/`tool_output` are deliberately absent from the contract -- they
 * hold truncated file bodies, so the panel renders `message` as the one-line
 * summary instead.
 */
export type AgentStep = {
  seq: number;
  node: string;
  iteration: number;
  tool_name: string | null;
  message: string | null;
  error: string | null;
  duration_ms: number | null;
  cost_microdollars: number | null;
  created_at: string;
};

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

/** Microdollars as currency, which is the only unit a user can read. */
export function formatCost(microdollars: number) {
  return new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    minimumFractionDigits: 2,
    // A whole run costs cents, so two decimals would round most steps to $0.00.
    maximumFractionDigits: microdollars < 1_000_000 ? 4 : 2,
  }).format(microdollars / 1_000_000);
}

/** A step duration, short enough to sit at the end of a one-line summary. */
export function formatDuration(milliseconds: number | null) {
  if (milliseconds === null) {
    return "";
  }
  return milliseconds < 1000 ? `${milliseconds}ms` : `${(milliseconds / 1000).toFixed(1)}s`;
}

type AgentState = {
  panelOpen: boolean;
  prompt: string;
  mode: AgentMode;
  task: AgentTask | null;
  steps: AgentStep[];
  files: AgentFileDiff[];
  // Whatever the server last said went wrong: a 409 for an active run, a 429
  // over the daily cap, a refused accept.
  message: string | null;
  busy: boolean;
  setPanelOpen: (open: boolean) => void;
  setPrompt: (prompt: string) => void;
  setMode: (mode: AgentMode) => void;
  submit: (projectId: string) => Promise<void>;
  resume: (projectId: string, taskId: number) => Promise<void>;
  loadLatest: (projectId: string) => Promise<void>;
  loadDiff: (projectId: string) => Promise<void>;
  cancel: (projectId: string) => Promise<void>;
  accept: (projectId: string, paths?: string[]) => Promise<void>;
  reject: (projectId: string, paths?: string[]) => Promise<void>;
  undo: (projectId: string) => Promise<void>;
  reset: () => void;
};

const INITIAL = {
  panelOpen: false,
  prompt: "",
  // Review, not auto: an agent that silently rewrites a thesis is not a good
  // first impression (design.md §12).
  mode: "review" as AgentMode,
  task: null,
  steps: [],
  files: [],
  message: null,
  busy: false,
};

function tasksPath(projectId: string) {
  return `/api/projects/${projectId}/agent/tasks`;
}

export const useAgentHook = create<AgentState>()((set, get) => ({
  ...INITIAL,

  setPanelOpen: (panelOpen) => set({ panelOpen }),
  setPrompt: (prompt) => set({ prompt }),
  setMode: (mode) => set({ mode }),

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

    set({ busy: true, message: null, steps: [], files: [], task: null });

    const { payload } = await requestApi<AgentTask>(tasksPath(projectId), {
      method: "POST",
      body: { prompt, mode: get().mode },
    });

    if (!payload.success || !payload.data) {
      set({ busy: false, message: payload.message ?? "Could not start the agent." });
      return;
    }

    set({ busy: false, prompt: "", task: payload.data });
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
      set({ task });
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
    const task = payload.data?.[0];

    if (!payload.success || !task) {
      return;
    }

    set({ task, steps: [], mode: task.mode });
    await fetchNewSteps(projectId, task.id, set, get);

    if (isInFlight(task.status)) {
      await get().resume(projectId, task.id);
      return;
    }
    if (task.status === "awaiting_review") {
      await get().loadDiff(projectId);
    }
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

    set({
      task: payload.data ?? get().task,
      message: payload.success ? null : payload.message,
    });
  },

  accept: (projectId, paths) => applyReview(projectId, "accept", paths, set, get),
  reject: (projectId, paths) => applyReview(projectId, "reject", paths, set, get),
  undo: (projectId) => applyReview(projectId, "undo", undefined, set, get),

  reset: () => set({ ...INITIAL, panelOpen: get().panelOpen }),
}));

type SetState = (partial: Partial<AgentState>) => void;
type GetState = () => AgentState;

/**
 * Fetch only the steps this client has not seen.
 *
 * The transcript is append-only, so paging from what is already held keeps
 * every poll after the first one small -- which matters because a long run's
 * transcript is the biggest thing on the wire.
 */
async function fetchNewSteps(
  projectId: string,
  taskId: number,
  set: SetState,
  get: GetState
) {
  const offset = get().steps.length;
  const { payload } = await requestApi<{ steps: AgentStep[]; total: number }>(
    `${tasksPath(projectId)}/${taskId}/steps?limit=${STEP_PAGE_SIZE}&offset=${offset}`
  );

  const incoming = payload.data?.steps;
  if (!payload.success || !incoming?.length) {
    return;
  }
  // The run may have been superseded while this was in flight.
  if (get().task?.id !== taskId) {
    return;
  }
  set({ steps: [...get().steps, ...incoming] });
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

  // No success message: the per-file statuses in the refreshed diff already
  // say what happened, and `message` is rendered as something that went wrong.
  const refreshed = await requestApi<AgentTask>(`${tasksPath(projectId)}/${task.id}`);
  set({ busy: false, task: refreshed.payload.data ?? get().task });
  await get().loadDiff(projectId);
}
