import { afterAll, beforeEach, describe, expect, it } from "bun:test";
import {
  axiosRequest,
  resetAxiosMock,
  respondInOrderWithApi,
  respondWithApi,
} from "../support/axios-mock";
import { quickSendToAgent } from "@/app/project/[id]/quick-agent-send";
import { POLL_BACKOFF_MS, useAgentHook, type AgentTask } from "@/app/project/[id]/use-agent-hook";
import { useProjectEditorHook } from "@/app/project/[id]/use-project-editor-hook";

/**
 * The floating chat is the quick way to send, so submitting it has to start a
 * real run and then hand off to the panel -- which is where the step list, the
 * totals and the review live.
 *
 * With a passage selected it must do the opposite and start nothing: rewriting
 * one sentence is a single AI call, not a plan/act/observe loop with tools and
 * compiles. That case is held for the quick-edit endpoint.
 */

const ORIGINAL_BACKOFF = [...POLL_BACKOFF_MS];

const agent = () => useAgentHook.getState();
const editor = () => useProjectEditorHook.getState();

/**
 * The editor fields this file touches, reset by name.
 *
 * Not a `getState()` snapshot taken at import: bun loads a test file only when
 * it reaches it, so a snapshot here would capture whatever an earlier file left
 * in the store -- which it did, as twelve stale prompts in `aiChatHistory`.
 */
function resetEditor(overrides: Record<string, unknown> = {}) {
  useProjectEditorHook.setState({
    projectId: "7",
    activeSidebarTab: "files",
    sidebarOpen: true,
    isAiChatExpanded: true,
    aiChatPrompt: "",
    aiChatHistory: [],
    editorInstance: null,
    ...overrides,
  });
}

function task(overrides: Partial<AgentTask> = {}): AgentTask {
  return {
    id: 11,
    status: "queued",
    mode: "review",
    prompt: "Tighten chapter 2.",
    iterations_used: 0,
    max_iterations: 25,
    compiles_used: 0,
    max_compiles: 20,
    tokens_used: 0,
    max_tokens: 2_000_000,
    cost_microdollars: 0,
    halt_reason: null,
    summary: null,
    review_expires_at: null,
    undo_available: false,
    created_at: "2026-12-02T10:00:00Z",
    started_at: null,
    finished_at: null,
    ...overrides,
  };
}

/** The POST, then one poll that lands on a terminal status, then its steps. */
function respondToOneShortRun(mode: AgentTask["mode"] = "review") {
  respondInOrderWithApi([
    { status: 201, success: true, data: task({ mode }) },
    { status: 200, success: true, data: task({ mode, status: "completed" }) },
    { status: 200, success: true, data: { steps: [], total: 0 } },
  ]);
}

const submittedBody = () => axiosRequest.mock.calls[0]?.[0]?.data;

/** Just enough editor for `hasEditorSelection`. */
function withSelection(isEmpty: boolean) {
  useProjectEditorHook.setState({
    editorInstance: {
      getSelection: () => ({ isEmpty: () => isEmpty }),
    } as unknown as NonNullable<ReturnType<typeof editor>["editorInstance"]>,
  });
}

// Both stores are module singletons shared with every other test file.
afterAll(() => {
  agent().reset();
  resetEditor({ projectId: null, isAiChatExpanded: false });
  POLL_BACKOFF_MS.splice(0, POLL_BACKOFF_MS.length, ...ORIGINAL_BACKOFF);
});

describe("quickSendToAgent", () => {
  beforeEach(() => {
    resetAxiosMock();
    agent().reset();
    resetEditor();
    // Keep the suite fast: the real backoff starts at 800ms.
    POLL_BACKOFF_MS.splice(0, POLL_BACKOFF_MS.length, ...ORIGINAL_BACKOFF.map(() => 1));
  });

  it("sends the prompt it captured before the box was cleared", async () => {
    respondToOneShortRun();
    editor().setAiChatPrompt("  Tighten chapter 2.  ");

    await quickSendToAgent();

    // The trimmed prompt, not the empty string the clear leaves behind.
    expect(submittedBody()).toEqual({ prompt: "Tighten chapter 2.", mode: "review" });
    expect(agent().task?.id).toBe(11);
  });

  it("opens the side panel on the Agent tab, where the run is reported", async () => {
    respondToOneShortRun();
    editor().setAiChatPrompt("Fix the bibliography.");

    await quickSendToAgent();

    expect(editor().activeSidebarTab).toBe("ai");
    expect(editor().sidebarOpen).toBe(true);
  });

  it("keeps the history, the clear and the collapse the box already had", async () => {
    respondToOneShortRun();
    editor().setAiChatPrompt("Number the equations.");

    await quickSendToAgent();

    expect(editor().aiChatHistory).toEqual(["Number the equations."]);
    expect(editor().aiChatPrompt).toBe("");
    expect(editor().isAiChatExpanded).toBe(false);
  });

  it("inherits the mode from the panel's toggle rather than inventing one", async () => {
    respondToOneShortRun("auto");
    agent().setMode("auto");
    editor().setAiChatPrompt("Fix every undefined reference.");

    await quickSendToAgent();

    expect(submittedBody()).toEqual({
      prompt: "Fix every undefined reference.",
      mode: "auto",
    });
  });

  it("does nothing at all on a whitespace-only prompt", async () => {
    editor().setAiChatPrompt("   ");

    await quickSendToAgent();

    expect(axiosRequest).not.toHaveBeenCalled();
    // No run, so nothing to hand off to: the panel stays as it was.
    expect(editor().activeSidebarTab).toBe("files");
    expect(editor().aiChatHistory).toEqual([]);
    expect(editor().aiChatPrompt).toBe("   ");
  });

  it("starts nothing while a passage is selected", async () => {
    // A selection means a single-call rewrite, which the quick-edit endpoint
    // will own. A full run for one sentence is far too slow and expensive.
    withSelection(false);
    editor().setAiChatPrompt("Rewrite this selection:\nA tighter opening.");

    await quickSendToAgent();

    expect(axiosRequest).not.toHaveBeenCalled();
    expect(agent().task).toBeNull();
    expect(editor().activeSidebarTab).toBe("files");
    // Falls through untouched: the box keeps the prompt and stays open, so the
    // quick-edit call can pick both up where this leaves off.
    expect(editor().aiChatPrompt).toBe("Rewrite this selection:\nA tighter opening.");
    expect(editor().isAiChatExpanded).toBe(true);
    expect(editor().aiChatHistory).toEqual([]);
  });

  it("still starts a run when the cursor is in the editor but nothing is selected", async () => {
    respondToOneShortRun();
    withSelection(true);
    editor().setAiChatPrompt("Add a results table.");

    await quickSendToAgent();

    // An empty selection is a cursor, not a passage.
    expect(submittedBody()).toEqual({ prompt: "Add a results table.", mode: "review" });
    expect(editor().activeSidebarTab).toBe("ai");
  });

  it("does nothing before a project has loaded", async () => {
    useProjectEditorHook.setState({ projectId: null });
    editor().setAiChatPrompt("Add a conclusion.");

    await quickSendToAgent();

    expect(axiosRequest).not.toHaveBeenCalled();
  });

  it("leaves a refusal on the panel it just opened", async () => {
    // 429 over the daily budget; a 409 for an already-active run reads the same.
    respondWithApi(429, {
      success: false,
      message: "You have used your agent budget for today.",
      data: null,
    });
    editor().setAiChatPrompt("Rewrite the abstract.");

    await quickSendToAgent();

    // The panel renders `message` as an alert, and it is on screen because the
    // quick send opened it -- no second error surface in the floating box.
    expect(agent().message).toContain("agent budget");
    expect(editor().activeSidebarTab).toBe("ai");
    expect(editor().sidebarOpen).toBe(true);
  });
});
