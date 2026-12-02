"use client";

import { useAgentHook } from "./use-agent-hook";
import { useProjectEditorHook } from "./use-project-editor-hook";

/**
 * The floating chat's submit: always a real agent run, handed off to the panel.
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
 * It no longer forks on the editor's selection. Rewriting a selected passage is
 * a single model call that lands in the document in place, so it fires from the
 * selection popup and reports itself there; routing it through this box meant a
 * chat surface expanding and showing progress for an edit that never belonged
 * to it. See `runQuickEditOnSelection`.
 */
export async function quickSendToAgent() {
  const editor = useProjectEditorHook.getState();
  // Before `submitAiChatPrompt`, which clears `aiChatPrompt`.
  const prompt = editor.aiChatPrompt.trim();

  if (!prompt || !editor.projectId) {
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
