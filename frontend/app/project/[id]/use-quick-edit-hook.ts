"use client";

import type { editor as MonacoEditor } from "monaco-editor";
import { create } from "zustand";
import { postApi } from "@/lib/http/client";

/**
 * The one-shot rewrite of a selected passage.
 *
 * Its own store rather than part of `use-agent-hook`: this is a single
 * blocking model call with no task, no steps, no totals and nothing to poll,
 * so none of a run's lifecycle applies. All it needs to hold is "in flight"
 * and "what went wrong", which is what the selection popup reads to show its
 * progress, its cancel and its refusals -- all of it beside the selection,
 * because that is where the user asked for the edit.
 *
 * The editor is passed in instead of read off `use-project-editor-hook` so
 * neither store learns about the other.
 */

/** Only the three methods the edit needs, so a test can hand in a stub. */
type QuickEditEditor = Pick<
  MonacoEditor.IStandaloneCodeEditor,
  "getSelection" | "getModel" | "executeEdits"
>;

type QuickEditRequest = {
  projectId: string;
  instruction: string;
  editor: QuickEditEditor;
  /** The active file's name, which tells the model what it is editing. */
  path?: string | null;
};

type QuickEditState = {
  busy: boolean;
  message: string | null;
  clearMessage: () => void;
  /**
   * Drops the in-flight call. The document is left exactly as it was and
   * nothing is reported: cancelling is a user action, not a failure.
   */
  cancel: () => void;
  /** True only when the replacement reached the document. */
  run: (request: QuickEditRequest) => Promise<boolean>;
};

/**
 * The in-flight call's controller.
 *
 * Module-scoped rather than in the store because nothing renders off it, and
 * the store is a singleton anyway -- `busy` already means there is at most one.
 */
let inFlight: AbortController | null = null;

export const useQuickEditHook = create<QuickEditState>()((set, get) => ({
  busy: false,
  message: null,

  clearMessage: () => set({ message: null }),

  cancel: () => {
    inFlight?.abort();
    inFlight = null;
    set({ busy: false, message: null });
  },

  run: async ({ projectId, instruction, editor, path }) => {
    if (get().busy) {
      return false;
    }

    const selection = editor.getSelection();
    const model = editor.getModel();
    // Verbatim: the indentation and the trailing newline are part of the range
    // the replacement is spliced back over, and the backend keeps them on
    // purpose. Trimming here would shift every line of the result.
    const selected = selection && model ? model.getValueInRange(selection) : "";

    if (!selection || !model || !selected.trim()) {
      return false;
    }

    set({ busy: true, message: null });
    const controller = new AbortController();
    inFlight = controller;

    // `selection` and `instruction` are separate fields on purpose: the passage
    // must cross verbatim, and inlining it into the instruction would also walk
    // straight into the backend's 2000-character instruction cap.
    const { payload } = await postApi<{ replacement: string }>(
      `/api/projects/${projectId}/agent/quick-edit`,
      { selection: selected, instruction, path: path ?? undefined },
      controller.signal,
    );

    // Cancelled while the call was out. `cancel` has already reset the store,
    // and an aborted request is not an error to report -- so this returns
    // without touching the document or the message.
    if (controller.signal.aborted) {
      return false;
    }

    inFlight = null;

    if (!payload.success || typeof payload.data?.replacement !== "string") {
      // The server writes the 413/422/429 wording for the user to read, so it
      // is shown rather than replaced with a generic line.
      set({ busy: false, message: payload.message ?? "Could not edit the selection." });
      return false;
    }

    // Short, but not instant: the passage can be edited while the call is out,
    // and writing the old range then splices the replacement over whatever
    // moved into it. Checking the text still matches is cheaper than losing it.
    if (model.getValueInRange(selection) !== selected) {
      set({ busy: false, message: "The selection changed, so the edit was not applied." });
      return false;
    }

    // One `executeEdits`, so the editor's own undo takes the whole passage back
    // in a single Ctrl+Z. That is the entire reversibility story here -- there
    // is no overlay and no review on this path.
    editor.executeEdits("quick-edit", [{ range: selection, text: payload.data.replacement }]);

    set({ busy: false, message: null });
    return true;
  },
}));
