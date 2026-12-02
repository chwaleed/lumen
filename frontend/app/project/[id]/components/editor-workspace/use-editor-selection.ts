"use client";

import { useCallback, useState } from "react";
import type { editor as MonacoEditor } from "monaco-editor";
import type { SelectionPopupState } from "@/app/project/[id]/components/selection-action-popup";
import { useProjectEditorHook } from "@/app/project/[id]/use-project-editor-hook";
import { useQuickEditHook } from "@/app/project/[id]/use-quick-edit-hook";

const POPUP_WIDTH = 256;
const POPUP_HEIGHT = 150;
const VIEWPORT_MARGIN = 8;
const EDITOR_SAFE_TOP = 56;

/**
 * What each popup button asks for.
 *
 * Whole instructions rather than prefixes pasted onto the passage: the passage
 * travels as the request's own `selection` field.
 */
const ACTION_INSTRUCTIONS = {
  "Proof read": "Proof read this passage. Fix spelling, grammar and punctuation only.",
  Rewrite: "Rewrite this passage so it reads better, keeping its meaning.",
  Improve: "Improve the clarity and flow of this passage, keeping its meaning.",
} as const;

export type SelectionAction = keyof typeof ACTION_INSTRUCTIONS;

const HIDDEN_POPUP: SelectionPopupState = { show: false, x: 0, y: 0, text: "" };

/**
 * The quick edit, fired straight from the selection.
 *
 * Not through the floating chat box: that box starts agent runs -- a
 * plan/act/observe loop with tools, compiles and a review panel -- and
 * rewriting one passage is a single model call with nothing to poll. So this
 * path opens no panel, starts no task, and reports its progress, its cancel and
 * its refusals in the popup beside the text.
 *
 * A plain function, not part of the hook, so the wiring is testable without a
 * DOM. It is the only place that knows both the editor store and the quick-edit
 * store.
 */
export async function runQuickEditOnSelection(instruction: string) {
  const { projectId, editorInstance, openFiles, activeFileId } = useProjectEditorHook.getState();

  if (!projectId || !editorInstance) {
    return false;
  }

  return useQuickEditHook.getState().run({
    projectId,
    instruction,
    editor: editorInstance,
    path: openFiles.find((file) => file.id === activeFileId)?.name,
  });
}

export function useEditorSelection() {
  const [popup, setPopup] = useState<SelectionPopupState>(HIDDEN_POPUP);
  const [prompt, setPrompt] = useState("");

  const clear = useCallback(() => {
    // Hiding the popup takes the progress and the cancel button with it, so an
    // edit still in flight would have nowhere left to report. Dropping it is
    // what the user asked for by clicking away, and leaves the document alone.
    useQuickEditHook.getState().cancel();
    setPopup((previous) => ({ ...previous, show: false }));
  }, []);

  const showForEditor = useCallback(
    (editor: MonacoEditor.IStandaloneCodeEditor) => {
      const selection = editor.getSelection();
      if (!selection || selection.isEmpty()) {
        clear();
        return;
      }

      const selectedText = editor.getModel()?.getValueInRange(selection) ?? "";
      const position = editor.getScrolledVisiblePosition(selection.getEndPosition());
      const domNode = editor.getDomNode();

      if (!position || !domNode || !selectedText.trim()) {
        clear();
        return;
      }

      const rect = domNode.getBoundingClientRect();
      const anchorX = rect.left + position.left;
      const anchorY = rect.top + position.top;
      const safeTop = rect.top + EDITOR_SAFE_TOP;

      const left = Math.min(
        Math.max(anchorX, VIEWPORT_MARGIN),
        window.innerWidth - POPUP_WIDTH - VIEWPORT_MARGIN,
      );

      // Prefer rendering above the selection, but fall below when there is no room.
      const topAbove = anchorY - POPUP_HEIGHT - VIEWPORT_MARGIN;
      const top = topAbove >= safeTop ? topAbove : anchorY + VIEWPORT_MARGIN;
      const clampedTop = Math.min(
        Math.max(top, safeTop),
        window.innerHeight - POPUP_HEIGHT - VIEWPORT_MARGIN,
      );

      setPopup({ show: true, x: left, y: clampedTop, text: selectedText });
    },
    [clear],
  );

  // The popup stays up on a refusal or a cancel, so the message lands next to
  // the passage and the instruction is still there to retry rather than retype.
  const runAction = async (action: SelectionAction) => {
    if (!popup.text.trim()) {
      return;
    }

    if (await runQuickEditOnSelection(ACTION_INSTRUCTIONS[action])) {
      clear();
    }
  };

  const submitPrompt = async () => {
    const instruction = prompt.trim();
    if (!popup.text.trim() || !instruction) {
      return;
    }

    if (await runQuickEditOnSelection(instruction)) {
      setPrompt("");
      clear();
    }
  };

  return { popup, prompt, setPrompt, clear, showForEditor, runAction, submitPrompt };
}

export type EditorSelection = ReturnType<typeof useEditorSelection>;
