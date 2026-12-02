import { afterAll, beforeEach, describe, expect, it } from "bun:test";
import { axiosRequest, resetAxiosMock, respondWithApi } from "../support/axios-mock";
import { useQuickEditHook } from "@/app/project/[id]/use-quick-edit-hook";
import { useProjectEditorHook } from "@/app/project/[id]/use-project-editor-hook";
import { runQuickEditOnSelection } from "@/app/project/[id]/components/editor-workspace/use-editor-selection";
import { useAgentHook } from "@/app/project/[id]/use-agent-hook";

const SELECTION = "  The results was good.\n";
const REPLACEMENT = "  The results were good.\n";

type Edit = { range: unknown; text: string };

/**
 * Only the three methods the hook uses. `range` is opaque to it -- whatever
 * `getSelection` hands back is what `executeEdits` has to be given, which is
 * the whole point of the range being read off the live editor.
 */
function fakeEditor(...texts: string[]) {
  const range = { startLineNumber: 3, startColumn: 1, endLineNumber: 4, endColumn: 1 };
  // One read per entry, then the last sticks -- so a test can make the range
  // hold something different the second time the hook looks at it.
  const reads = texts.length > 0 ? [...texts] : [SELECTION];
  const edits: Edit[][] = [];

  return {
    edits,
    getSelection: () => range,
    getModel: () => ({
      getValueInRange: () => (reads.length > 1 ? reads.shift()! : reads[0]),
    }),
    executeEdits: (_source: string, applied: Edit[]) => {
      edits.push(applied);
      return true;
    },
  };
}

function run(editor: ReturnType<typeof fakeEditor>, instruction = "fix the grammar") {
  return useQuickEditHook.getState().run({
    projectId: "p1",
    instruction,
    // The stub carries exactly the `Pick` the hook asks for.
    editor: editor as never,
    path: "chapters/one.tex",
  });
}

function requestBody() {
  return axiosRequest.mock.calls.at(-1)?.[0]?.data as Record<string, unknown>;
}

/**
 * Reset by name, not from a `getState()` snapshot taken at import: bun loads a
 * file only when it reaches it, so a snapshot here captures whatever an earlier
 * file left in these singleton stores.
 */
function resetEditor(overrides: Record<string, unknown> = {}) {
  useProjectEditorHook.setState({
    projectId: "p1",
    activeSidebarTab: "files",
    isAiChatExpanded: true,
    aiChatPrompt: "",
    aiChatHistory: [],
    activeFileId: null,
    openFiles: [],
    editorInstance: null,
    ...overrides,
  });
}

beforeEach(() => {
  resetAxiosMock();
  useQuickEditHook.setState({ busy: false, message: null });
  useAgentHook.getState().reset();
  resetEditor();
});

afterAll(() => {
  // Both stores are shared with every other test file.
  useAgentHook.getState().reset();
  resetEditor({ projectId: null, isAiChatExpanded: false });
});

describe("useQuickEditHook.run", () => {
  it("posts the selection verbatim and splices the replacement in one edit", async () => {
    respondWithApi(200, { success: true, message: "Edit ready.", data: { replacement: REPLACEMENT } });
    const editor = fakeEditor();

    const applied = await run(editor);

    expect(applied).toBe(true);
    expect(axiosRequest.mock.calls.at(-1)?.[0]?.url).toBe("/api/projects/p1/agent/quick-edit");
    expect(requestBody()).toEqual({
      selection: SELECTION,
      instruction: "fix the grammar",
      path: "chapters/one.tex",
    });

    // One call, one edit: the editor's own undo then reverses it in one step.
    expect(editor.edits).toHaveLength(1);
    expect(editor.edits[0]).toEqual([{ range: editor.getSelection(), text: REPLACEMENT }]);
    expect(useQuickEditHook.getState()).toMatchObject({ busy: false, message: null });
  });

  it("surfaces the server's message and leaves the document untouched", async () => {
    respondWithApi(429, {
      success: false,
      message: "You have used today's AI budget. Try again tomorrow.",
      data: null,
    });
    const editor = fakeEditor();

    const applied = await run(editor);

    expect(applied).toBe(false);
    expect(editor.edits).toHaveLength(0);
    expect(useQuickEditHook.getState().message).toBe(
      "You have used today's AI budget. Try again tomorrow.",
    );
    expect(useQuickEditHook.getState().busy).toBe(false);
  });

  it("holds busy while the call is out and refuses a second submit", async () => {
    respondWithApi(200, { success: true, data: { replacement: REPLACEMENT } });
    const editor = fakeEditor();

    const inFlight = run(editor);
    expect(useQuickEditHook.getState().busy).toBe(true);

    expect(await run(editor)).toBe(false);
    expect(await inFlight).toBe(true);
    expect(editor.edits).toHaveLength(1);
    expect(axiosRequest).toHaveBeenCalledTimes(1);
  });

  it("does not write a stale range when the passage moved mid-call", async () => {
    respondWithApi(200, { success: true, data: { replacement: REPLACEMENT } });
    // The user typed in the selection while the request was out, so the second
    // read of the same range comes back different.
    const editor = fakeEditor(SELECTION, "  Something else entirely.\n");

    expect(await run(editor)).toBe(false);
    expect(editor.edits).toHaveLength(0);
    expect(useQuickEditHook.getState().message).toContain("selection changed");
  });

  it("ignores a whitespace-only selection without calling the API", async () => {
    const editor = fakeEditor("   \n  ");

    expect(await run(editor)).toBe(false);
    expect(axiosRequest).not.toHaveBeenCalled();
  });
});

describe("useQuickEditHook.cancel", () => {
  /** The signal the client was handed, so the abort is the real one. */
  function sentSignal() {
    return (axiosRequest.mock.calls.at(-1)?.[0] as { signal?: AbortSignal } | undefined)?.signal;
  }

  it("aborts the request and reports nothing at all", async () => {
    respondWithApi(200, { success: true, data: { replacement: REPLACEMENT } });
    const editor = fakeEditor();

    const inFlight = run(editor);
    const signal = sentSignal();
    expect(signal?.aborted).toBe(false);

    useQuickEditHook.getState().cancel();

    expect(signal?.aborted).toBe(true);
    expect(await inFlight).toBe(false);

    // The document is untouched and the cancel is not an error: a user action
    // has no message to show.
    expect(editor.edits).toHaveLength(0);
    expect(useQuickEditHook.getState()).toMatchObject({ busy: false, message: null });
  });

  it("frees the next submit, which is not refused as a double send", async () => {
    respondWithApi(200, { success: true, data: { replacement: REPLACEMENT } });
    const editor = fakeEditor();

    const cancelled = run(editor);
    useQuickEditHook.getState().cancel();
    await cancelled;

    expect(await run(editor)).toBe(true);
    expect(editor.edits).toHaveLength(1);
  });

  it("does nothing when no edit is in flight", () => {
    useQuickEditHook.getState().cancel();

    expect(useQuickEditHook.getState()).toMatchObject({ busy: false, message: null });
  });
});

describe("runQuickEditOnSelection", () => {
  function selectedEditor(editor: ReturnType<typeof fakeEditor>) {
    resetEditor({
      activeFileId: "f1",
      openFiles: [{ id: "f1", name: "one.tex" }],
      editorInstance: editor as never,
    });
  }

  it("sends the instruction and the passage as separate fields", async () => {
    respondWithApi(200, { success: true, data: { replacement: REPLACEMENT } });
    const editor = fakeEditor();
    selectedEditor(editor);

    expect(await runQuickEditOnSelection("Rewrite this passage.")).toBe(true);

    // The passage is never inlined into the instruction -- that is what the
    // backend's 2000-character instruction cap used to choke on.
    expect(requestBody()).toEqual({
      selection: SELECTION,
      instruction: "Rewrite this passage.",
      path: "one.tex",
    });
    expect(editor.edits).toHaveLength(1);
  });

  it("starts no agent run and leaves the chat box alone", async () => {
    respondWithApi(200, { success: true, data: { replacement: REPLACEMENT } });
    selectedEditor(fakeEditor());

    await runQuickEditOnSelection("Rewrite this passage.");

    // Not a run: no task, no panel, no expanded chat.
    expect(useAgentHook.getState().task).toBeNull();
    expect(useProjectEditorHook.getState().activeSidebarTab).toBe("files");
    expect(useProjectEditorHook.getState().aiChatPrompt).toBe("");
    expect(axiosRequest.mock.calls.at(-1)?.[0]?.url).toBe("/api/projects/p1/agent/quick-edit");
    expect(axiosRequest).toHaveBeenCalledTimes(1);
  });

  it("does nothing without a mounted editor", async () => {
    resetEditor({ editorInstance: null });

    expect(await runQuickEditOnSelection("Rewrite this passage.")).toBe(false);
    expect(axiosRequest).not.toHaveBeenCalled();
  });
});
