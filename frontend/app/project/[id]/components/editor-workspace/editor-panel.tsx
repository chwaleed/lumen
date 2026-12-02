"use client";

import type { editor as MonacoEditor } from "monaco-editor";
import { Loader2, PanelLeftOpen } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useThemeStore } from "@/lib/stores/theme-store";
import { ImagePreview } from "./image-preview";
import { EditorFileTabs } from "@/app/project/[id]/components/editor-file-tabs";
import { FloatingAiChat } from "@/app/project/[id]/components/floating-ai-chat";
import { MonacoLatexEditor } from "@/app/project/[id]/components/monaco-latex-editor";
import { SelectionActionPopup } from "@/app/project/[id]/components/selection-action-popup";
import { quickSendToAgent } from "@/app/project/[id]/quick-agent-send";
import { useProjectEditorHook, type EditorFile } from "@/app/project/[id]/use-project-editor-hook";
import { useQuickEditHook } from "@/app/project/[id]/use-quick-edit-hook";
import type { EditorSelection } from "./use-editor-selection";

type EditorPanelProps = {
  activeFile: EditorFile | null;
  activeFileContent: string;
  activeFileIsImage: boolean;
  selection: EditorSelection;
  onEditorMount: (editor: MonacoEditor.IStandaloneCodeEditor) => void;
};

function EditorPanelBody({
  activeFile,
  activeFileContent,
  activeFileIsImage,
  onEditorMount,
}: Omit<EditorPanelProps, "selection">) {
  const theme = useThemeStore((state) => state.theme);
  const wordWrap = useProjectEditorHook((state) => state.wordWrap);
  const projectId = useProjectEditorHook((state) => state.projectId);
  const projectStatus = useProjectEditorHook((state) => state.projectStatus);
  const projectErrorMessage = useProjectEditorHook((state) => state.projectErrorMessage);

  if (activeFile && activeFileIsImage) {
    return (
      <div className="min-h-0 flex-1 overflow-hidden">
        <ImagePreview
          key={activeFile.id}
          projectId={projectId}
          fileId={activeFile.id}
          name={activeFile.name}
        />
      </div>
    );
  }

  if (activeFile) {
    return (
      <div className="min-h-0 flex-1 overflow-hidden">
        <MonacoLatexEditor
          value={activeFileContent}
          isDarkMode={theme === "dark"}
          wordWrap={wordWrap}
          onMount={onEditorMount}
        />
      </div>
    );
  }

  if (projectStatus === "loading") {
    return (
      <div className="flex min-h-0 flex-1 items-center justify-center text-sm text-muted-foreground">
        Loading project...
      </div>
    );
  }

  if (projectErrorMessage) {
    return (
      <div className="flex min-h-0 flex-1 items-center justify-center p-6">
        <p className="rounded-xl border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {projectErrorMessage}
        </p>
      </div>
    );
  }

  return (
    <div className="flex min-h-0 flex-1 items-center justify-center text-sm text-muted-foreground">
      No file open. Select a file from the sidebar.
    </div>
  );
}

function EditorPanelTabs({ onInteract }: { onInteract: () => void }) {
  const openFiles = useProjectEditorHook((state) => state.openFiles);
  const activeFileId = useProjectEditorHook((state) => state.activeFileId);
  const sidebarOpen = useProjectEditorHook((state) => state.sidebarOpen);
  const setSidebarOpen = useProjectEditorHook((state) => state.setSidebarOpen);
  const setActiveFile = useProjectEditorHook((state) => state.setActiveFile);
  const closeFile = useProjectEditorHook((state) => state.closeFile);

  return (
    <div className="flex items-center border-b bg-muted/20">
      <div className="flex min-w-0 flex-1 items-center">
        {!sidebarOpen ? (
          <Button
            variant="ghost"
            size="icon"
            className="ml-2 size-8 shrink-0"
            onClick={() => setSidebarOpen(true)}
          >
            <PanelLeftOpen className="size-4" />
          </Button>
        ) : null}

        {/* No trailing spacer: it claimed flex-1 too, so the tab strip only
            ever got half the editor's width and started scrolling at half the
            tabs it could actually hold. */}
        <EditorFileTabs
          files={openFiles}
          activeFileId={activeFileId}
          onSelectFile={(fileId) => {
            onInteract();
            setActiveFile(fileId);
          }}
          onCloseFile={(fileId) => {
            onInteract();
            closeFile(fileId);
          }}
        />
      </div>
    </div>
  );
}

function EditorPanelAiChat() {
  const isAiChatExpanded = useProjectEditorHook((state) => state.isAiChatExpanded);
  const aiChatPrompt = useProjectEditorHook((state) => state.aiChatPrompt);
  const aiChatHistory = useProjectEditorHook((state) => state.aiChatHistory);
  const setAiChatExpanded = useProjectEditorHook((state) => state.setAiChatExpanded);
  const setAiChatPrompt = useProjectEditorHook((state) => state.setAiChatPrompt);

  return (
    <FloatingAiChat
      expanded={isAiChatExpanded}
      prompt={aiChatPrompt}
      history={aiChatHistory}
      onExpand={() => setAiChatExpanded(true)}
      onCollapse={() => setAiChatExpanded(false)}
      onPromptChange={setAiChatPrompt}
      onSubmit={() => void quickSendToAgent()}
      onHistorySelect={setAiChatPrompt}
    />
  );
}

/**
 * Sits directly above the floating box, which is where the quick edit was
 * asked for. A refusal has nowhere else to go on this path -- the agent panel
 * is not involved and is deliberately left closed.
 */
function EditorPanelQuickEditStatus() {
  const busy = useQuickEditHook((state) => state.busy);
  const message = useQuickEditHook((state) => state.message);
  const clearMessage = useQuickEditHook((state) => state.clearMessage);

  if (!busy && !message) {
    return null;
  }

  return (
    <div className="absolute bottom-20 right-6 z-20 max-w-[calc(100%-3rem)] md:max-w-[450px]">
      {busy ? (
        <p
          role="status"
          className="flex items-center gap-2 rounded-xl border bg-background px-3 py-2 text-sm text-muted-foreground shadow-lg"
        >
          <Loader2 className="size-4 shrink-0 animate-spin" />
          Editing the selection...
        </p>
      ) : (
        <button
          type="button"
          aria-label="Dismiss the quick edit error"
          onClick={clearMessage}
          className="rounded-xl border border-destructive/30 bg-destructive/10 px-3 py-2 text-left text-sm text-destructive shadow-lg"
        >
          {message}
        </button>
      )}
    </div>
  );
}

export function EditorPanel({ selection, ...bodyProps }: EditorPanelProps) {
  return (
    <div className="relative flex h-full min-h-0 flex-col bg-background">
      <EditorPanelTabs onInteract={selection.clear} />

      <EditorPanelBody {...bodyProps} />

      <SelectionActionPopup
        popup={selection.popup}
        prompt={selection.prompt}
        setPrompt={selection.setPrompt}
        onSubmitPrompt={selection.submitPrompt}
        onSelectAction={selection.runAction}
      />

      <EditorPanelQuickEditStatus />

      <EditorPanelAiChat />
    </div>
  );
}
