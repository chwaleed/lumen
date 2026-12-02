"use client";

import { useAgentHook } from "./use-agent-hook";
import { useProjectEditorHook } from "./use-project-editor-hook";
import { useQuickEditHook } from "./use-quick-edit-hook";

/**
 * The floating chat's submit: a quick edit when a passage is selected,
 * otherwise a real run handed off to the panel.
 *
 * Composed here, in neither store, on purpose. The editor store has no business
 * knowing the agent exists and the agent store has no business knowing about
 * sidebar tabs, so this one module is the only thing that knows both. A plain
 * function rather than a hook so the wiring is testable without a DOM.
 *
 * The floating box is only the quick way to send. The step list, the totals and
 * the per-file review all live in the panel, which is why this opens it and
 * then stays out of the way -- including for a refusal, which `useAgentHook`
 * reports as its `message` and the panel renders as an alert.
 *
 * Only the no-selection case belongs to the agent. See `hasEditorSelection`.
 * A cursor with nothing selected is not a passage, so it is a run.
 */
export async function quickSendToAgent() {
  const editor = useProjectEditorHook.getState();
  // Before `submitAiChatPrompt`, which clears `aiChatPrompt`.
  const prompt = editor.aiChatPrompt.trim();

  if (!prompt || !editor.projectId) {
    return;
  }

  // A prompt sent while a passage is selected is a single AI call, not an agent
  // run: a plan/act/observe loop with tools, compiles and an overlay review is
  // far too slow and expensive to rewrite one sentence. So this path does not
  // open the panel and starts no task -- it rewrites the selection in place and
  // leaves the editor's own undo as the way back.
  if (editor.editorInstance && hasEditorSelection()) {
    const activeFile = editor.openFiles.find((file) => file.id === editor.activeFileId);
    const applied = await useQuickEditHook.getState().run({
      projectId: editor.projectId,
      instruction: prompt,
      editor: editor.editorInstance,
      path: activeFile?.name,
    });

    // Only on success: a refused edit leaves the prompt in the box to retry,
    // next to the message `useQuickEditHook` is now holding.
    if (applied) {
      editor.submitAiChatPrompt();
    }
    return;
  }

  // Keeps the history, the clear and the collapse the floating box already had.
  editor.submitAiChatPrompt();

  // No second mode control: `submit` reads `mode` off the agent store, so a
  // quick send behaves the way the panel's toggle was last left.
  useAgentHook.getState().setPrompt(prompt);

  // `setActiveSidebarTab` opens the sidebar itself, so the tab and the panel
  // come up in one call.
  editor.setActiveSidebarTab("ai");

  await useAgentHook.getState().submit(editor.projectId);
}

/**
 * Is a passage selected in the editor right now?
 *
 * Read off the live editor rather than tracked as another store flag: the
 * selection-action popup leaves Monaco's selection standing when it writes its
 * prefixed prompt into the box, and the quick-edit call will need that very
 * range to write its replacement back. `editorInstance` is null while an image
 * is open, which is correctly "no selection".
 */
function hasEditorSelection() {
  const selection = useProjectEditorHook.getState().editorInstance?.getSelection();
  return Boolean(selection && !selection.isEmpty());
}
