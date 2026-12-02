"use client";

import type { editor as MonacoEditor } from "monaco-editor";
import { create } from "zustand";
import { addNode, deleteNode, moveNode, updateNode } from "@/components/editor-sidebar/file-tree-utils";
import type { FileNode } from "@/components/editor-sidebar";
import { postApi, requestApi } from "@/lib/http/client";
import {
  UPLOADABLE_EXTENSIONS,
  buildFileTree,
  createFileContents,
  createSnapshotVersions,
  fileExtension,
  findInitialOpenFile,
  isUploadable,
  type ProjectDetail,
  type ProjectFileEntry,
} from "@/lib/projects";

export type SidebarTab = "files" | "ai";

export type EditorFile = {
  id: string;
  name: string;
  mimeType?: string | null;
  fileUrl?: string | null;
};

type LoadStatus = "idle" | "loading" | "loaded" | "error";

type CreateEntryType = "file" | "folder";

type PresignedUploadResponse = {
  upload_url: string;
  file_url: string;
  object_key: string;
  headers: Record<string, string>;
};

type ProjectEditorState = {
  projectId: string | null;
  projectName: string;
  projectStatus: LoadStatus;
  projectErrorMessage: string | null;
  filesTree: FileNode[];
  activeSidebarTab: SidebarTab;
  sidebarOpen: boolean;
  editorOpen: boolean;
  previewOpen: boolean;
  wordWrap: boolean;
  editorInstance: MonacoEditor.IStandaloneCodeEditor | null;
  openFiles: EditorFile[];
  activeFileId: string | null;
  fileContents: Record<string, string>;
  savedFileContents: Record<string, string>;
  snapshotVersions: Record<string, number>;
  isAiChatExpanded: boolean;
  aiChatPrompt: string;
  aiChatHistory: string[];
  setActiveSidebarTab: (tab: SidebarTab) => void;
  setSidebarOpen: (open: boolean) => void;
  setEditorOpen: (open: boolean) => void;
  setPreviewOpen: (open: boolean) => void;
  toggleWordWrap: () => void;
  setEditorInstance: (editor: MonacoEditor.IStandaloneCodeEditor | null) => void;
  setAiChatExpanded: (expanded: boolean) => void;
  setAiChatPrompt: (value: string) => void;
  submitAiChatPrompt: () => void;
  initializeForViewport: (isMobile: boolean) => void;
  loadProject: (projectId: string) => Promise<void>;
  syncFilesFromServer: () => Promise<void>;
  openFile: (file: FileNode) => void;
  createEntry: (parentId: string | null, type: CreateEntryType, name: string) => Promise<void>;
  uploadFile: (parentId: string | null, file: File) => Promise<void>;
  renameProject: (name: string) => Promise<boolean>;
  renameEntry: (entryId: string, name: string) => Promise<boolean>;
  moveEntry: (entryId: string, parentId: string | null) => Promise<boolean>;
  deleteEntry: (entryId: string) => Promise<boolean>;
  createUntitledFile: () => Promise<void>;
  closeFile: (fileId: string) => void;
  setActiveFile: (fileId: string) => void;
  setActiveFileContent: (value: string) => void;
  setFileContent: (fileId: string, value: string) => void;
  setFileSnapshotVersion: (fileId: string, version: number) => void;
  saveActiveFile: () => Promise<boolean>;
  saveFile: (fileId: string) => Promise<boolean>;
  saveDirtyFiles: () => Promise<boolean>;
  cutSelection: () => Promise<void>;
  copySelection: () => Promise<void>;
  pasteSelection: () => Promise<void>;
  insertSnippet: (textToInsert: string) => void;
};

function withOpenFile(state: ProjectEditorState, file: FileNode | EditorFile) {
  const fileId = file.id;
  const hasOpenTab = state.openFiles.some((file) => file.id === fileId);
  const openFiles = hasOpenTab
    ? state.openFiles.map((openFile) =>
        openFile.id === fileId
          ? {
              ...openFile,
              name: file.name,
              mimeType: file.mimeType,
              fileUrl: file.fileUrl,
            }
          : openFile
      )
    : [
        ...state.openFiles,
        {
          id: fileId,
          name: file.name,
          mimeType: file.mimeType,
          fileUrl: file.fileUrl,
        },
      ];
  const hasContent = Object.prototype.hasOwnProperty.call(state.fileContents, fileId);
  const fileContents = hasContent ? state.fileContents : { ...state.fileContents, [fileId]: "" };

  return {
    openFiles,
    activeFileId: fileId,
    fileContents,
  };
}

function getDefaultEntryName(tree: FileNode[], type: CreateEntryType) {
  const existingNames = new Set<string>();

  const collectNames = (nodes: FileNode[]) => {
    for (const node of nodes) {
      existingNames.add(node.name);
      if (node.children) {
        collectNames(node.children);
      }
    }
  };

  collectNames(tree);

  const baseName = type === "file" ? "new_file" : "New Folder";
  const extension = type === "file" ? ".tex" : "";

  let candidate = `${baseName}${extension}`;
  let counter = 2;
  while (existingNames.has(candidate)) {
    candidate = `${baseName}_${counter}${extension}`;
    counter += 1;
  }

  return candidate;
}

function createFileNode(entry: ProjectFileEntry): FileNode {
  return {
    id: String(entry.id),
    name: entry.name,
    type: entry.type,
    mimeType: entry.mime_type,
    fileUrl: entry.file_url,
    isOpen: entry.type === "folder",
    children: entry.type === "folder" ? [] : undefined,
  };
}

function renameOpenFiles(openFiles: EditorFile[], entryId: string, name: string) {
  return openFiles.map((file) => (file.id === entryId ? { ...file, name } : file));
}

function collectDescendantIds(nodes: FileNode[], targetId: string): string[] {
  for (const node of nodes) {
    if (node.id === targetId) {
      return collectNodeIds(node);
    }

    if (node.children) {
      const nestedIds = collectDescendantIds(node.children, targetId);
      if (nestedIds.length > 0) {
        return nestedIds;
      }
    }
  }

  return [];
}

function collectNodeIds(node: FileNode): string[] {
  const childIds = (node.children ?? []).flatMap((childNode) => collectNodeIds(childNode));
  return [node.id, ...childIds];
}

function removeFileContents(fileContents: Record<string, string>, entryIds: Set<string>) {
  return Object.fromEntries(
    Object.entries(fileContents).filter(([fileId]) => !entryIds.has(fileId))
  );
}

function removeSnapshotVersions(snapshotVersions: Record<string, number>, entryIds: Set<string>) {
  return Object.fromEntries(
    Object.entries(snapshotVersions).filter(([fileId]) => !entryIds.has(fileId))
  );
}

function initializeProjectState(project: ProjectDetail) {
  const tree = buildFileTree(project.files);
  const fileContents = createFileContents(project.files);
  const savedFileContents = createFileContents(project.files);
  const snapshotVersions = createSnapshotVersions(project.files);
  const initialFile = findInitialOpenFile(project.files);

  return {
    projectId: String(project.id),
    projectName: project.name,
    projectStatus: "loaded" as const,
    projectErrorMessage: null,
    filesTree: tree,
    openFiles: initialFile
      ? [
          {
            id: String(initialFile.id),
            name: initialFile.name,
            mimeType: initialFile.mime_type,
            fileUrl: initialFile.file_url,
          },
        ]
      : [],
    activeFileId: initialFile ? String(initialFile.id) : null,
    fileContents,
    savedFileContents,
    snapshotVersions,
  };
}

export const useProjectEditorHook = create<ProjectEditorState>()((set, get) => ({
  projectId: null,
  projectName: "Project",
  projectStatus: "idle",
  projectErrorMessage: null,
  filesTree: [],
  activeSidebarTab: "files",
  sidebarOpen: true,
  editorOpen: true,
  previewOpen: true,
  wordWrap: true,
  editorInstance: null,
  openFiles: [],
  activeFileId: null,
  fileContents: {},
  savedFileContents: {},
  snapshotVersions: {},
  isAiChatExpanded: false,
  aiChatPrompt: "",
  aiChatHistory: [],
  setActiveSidebarTab: (tab) => set({ activeSidebarTab: tab, sidebarOpen: true }),
  setSidebarOpen: (open) => set({ sidebarOpen: open }),
  setEditorOpen: (open) =>
    set((state) => {
      if (!open && !state.previewOpen) {
        return state;
      }
      return { editorOpen: open };
    }),
  setPreviewOpen: (open) =>
    set((state) => {
      if (!open && !state.editorOpen) {
        return state;
      }
      return { previewOpen: open };
    }),
  toggleWordWrap: () => set((state) => ({ wordWrap: !state.wordWrap })),
  setEditorInstance: (editor) => set({ editorInstance: editor }),
  setAiChatExpanded: (expanded) => set({ isAiChatExpanded: expanded }),
  setAiChatPrompt: (value) => set({ aiChatPrompt: value }),
  submitAiChatPrompt: () =>
    set((state) => {
      const prompt = state.aiChatPrompt.trim();
      if (!prompt) {
        return state;
      }

      const nextHistory = [prompt, ...state.aiChatHistory.filter((item) => item !== prompt)].slice(0, 10);

      return {
        aiChatPrompt: "",
        aiChatHistory: nextHistory,
        isAiChatExpanded: false,
      };
    }),
  initializeForViewport: (isMobile) =>
    set({
      sidebarOpen: !isMobile,
      editorOpen: true,
      previewOpen: !isMobile,
    }),
  loadProject: async (projectId) => {
    const { projectId: loadedProjectId, projectStatus } = get();

    if (loadedProjectId === projectId && projectStatus === "loaded") {
      return;
    }

    set({
      projectId,
      projectStatus: "loading",
      projectErrorMessage: null,
    });

    try {
      const { status, payload } = await requestApi<ProjectDetail>(`/api/projects/${projectId}`);

      if (status < 200 || status >= 300 || !payload.success || !payload.data) {
        set({
          projectStatus: "error",
          projectErrorMessage: payload.message ?? "Unable to load this project right now.",
        });
        return;
      }

      set(initializeProjectState(payload.data));
    } catch {
      set({
        projectStatus: "error",
        projectErrorMessage: "Unable to reach the project service. Please try again.",
      });
    }
  },
  /**
   * Re-read every file from the server, for when something OTHER than the
   * editor changed the project -- today that means accepting or undoing an
   * agent review.
   *
   * `loadProject` cannot do this: it returns early once the project is loaded,
   * and `initializeProjectState` resets the open tabs and the active file, so
   * calling it again would either do nothing or throw the user back to
   * `main.tex`. This keeps the tabs and replaces only what the server owns.
   *
   * Not merely cosmetic. `saveFile` sends `range_length: savedContent.length`
   * against the content it last saw, so an editor still holding the pre-accept
   * text would, on the next save, overwrite the change the user just accepted
   * with the version the agent edited away.
   */
  syncFilesFromServer: async () => {
    const { projectId } = get();

    if (!projectId) {
      return;
    }

    const { status, payload } = await requestApi<ProjectDetail>(`/api/projects/${projectId}`);

    if (status < 200 || status >= 300 || !payload.success || !payload.data) {
      // Left deliberately silent: this runs after an accept that already
      // succeeded, and a failed refresh is a stale view rather than lost work.
      return;
    }

    const project = payload.data;

    if (!Array.isArray(project.files)) {
      // A response without a file list is nothing to merge. Returning rather
      // than letting `createFileContents` throw matters because this runs
      // inside `applyReview` AFTER the accept succeeded: an exception here
      // would skip the `busy: false` behind it and leave the panel stuck on a
      // change that actually landed.
      return;
    }

    const serverContents = createFileContents(project.files);

    set((state) => {
      const fileContents = { ...state.fileContents };

      for (const [fileId, serverContent] of Object.entries(serverContents)) {
        const buffer = state.fileContents[fileId];
        const previouslySaved = state.savedFileContents[fileId];
        // Unsaved typing is the user's, so it survives. `savedFileContents`
        // still moves to the server's copy below, which is the half that
        // matters: the next save then diffs against what is actually on disk
        // instead of clobbering it.
        const isDirty = buffer !== undefined && buffer !== previouslySaved;

        if (!isDirty) {
          fileContents[fileId] = serverContent;
        }
      }

      // Undo of an `op=create` deletes the entry, so a tab can outlive its file.
      const liveIds = new Set(Object.keys(serverContents));
      const openFiles = state.openFiles.filter((file) => liveIds.has(file.id));
      const activeSurvives = state.activeFileId !== null && liveIds.has(state.activeFileId);

      return {
        filesTree: buildFileTree(project.files),
        fileContents,
        savedFileContents: serverContents,
        snapshotVersions: createSnapshotVersions(project.files),
        openFiles,
        activeFileId: activeSurvives ? state.activeFileId : (openFiles.at(-1)?.id ?? null),
      };
    });
  },
  openFile: (file) => set((state) => withOpenFile(state, file)),
  createEntry: async (parentId, type, name) => {
    const { projectId } = get();

    if (!projectId) {
      return;
    }

    const { status, payload } = await postApi<ProjectFileEntry>(`/api/projects/${projectId}/files`, {
      name,
      type,
      parent_id: parentId ? Number(parentId) : null,
      mime_type: type === "file" ? "text/x-tex" : null,
    });

    if (status < 200 || status >= 300 || !payload.success || !payload.data) {
      set({
        projectErrorMessage: payload.message ?? "Unable to create a new entry right now.",
      });
      return;
    }

    const newEntry = payload.data;
    const fileNode = createFileNode(newEntry);

    set((state) => {
      const nextFilesTree = addNode(state.filesTree, parentId ?? "root", fileNode);

      if (newEntry.type === "folder") {
        return {
          filesTree: nextFilesTree,
          projectErrorMessage: null,
        };
      }

      const fileId = String(newEntry.id);
      const nextState = withOpenFile(
        {
          ...state,
          filesTree: nextFilesTree,
          fileContents: {
            ...state.fileContents,
            [fileId]: newEntry.content ?? "",
          },
          savedFileContents: {
            ...state.savedFileContents,
            [fileId]: newEntry.content ?? "",
          },
          snapshotVersions: {
            ...state.snapshotVersions,
            [fileId]: newEntry.snapshot_version ?? 0,
          },
        },
        fileNode
      );

      return {
        filesTree: nextFilesTree,
        projectErrorMessage: null,
        openFiles: nextState.openFiles,
        activeFileId: nextState.activeFileId,
        fileContents: {
          ...nextState.fileContents,
          [fileId]: newEntry.content ?? "",
        },
        savedFileContents: {
          ...state.savedFileContents,
          [fileId]: newEntry.content ?? "",
        },
        snapshotVersions: {
          ...state.snapshotVersions,
          [fileId]: newEntry.snapshot_version ?? 0,
        },
      };
    });
  },
  uploadFile: async (parentId, file) => {
    const { projectId } = get();

    if (!projectId) {
      return;
    }

    if (!isUploadable(file.name)) {
      set({
        projectErrorMessage: `${fileExtension(file.name) || "Files without an extension"} cannot be uploaded. Allowed: ${UPLOADABLE_EXTENSIONS.join(", ")}.`,
      });
      return;
    }

    const contentType = file.type;
    const presignedResult = await postApi<PresignedUploadResponse>("/api/uploads/presigned-url", {
      project_id: Number(projectId),
      file_name: file.name,
      // Advisory: the backend decides the real type from the extension.
      content_type: contentType || null,
      // Signed into the upload URL, so S3 rejects a body of any other length.
      size_bytes: file.size,
    });

    if (
      presignedResult.status < 200 ||
      presignedResult.status >= 300 ||
      !presignedResult.payload.success ||
      !presignedResult.payload.data
    ) {
      set({
        projectErrorMessage: presignedResult.payload.message ?? "Unable to prepare this upload right now.",
      });
      return;
    }

    const uploadTarget = presignedResult.payload.data;
    const signedContentType = uploadTarget.headers["Content-Type"] ?? contentType;
    const uploadResponse = await fetch(uploadTarget.upload_url, {
      method: "PUT",
      headers: {
        "Content-Type": signedContentType,
      },
      body: file,
    });

    if (!uploadResponse.ok) {
      set({
        projectErrorMessage: "Unable to upload this file to storage right now.",
      });
      return;
    }

    const createResult = await postApi<ProjectFileEntry>(`/api/projects/${projectId}/files`, {
      name: file.name,
      type: "file",
      parent_id: parentId ? Number(parentId) : null,
      mime_type: signedContentType,
      file_url: uploadTarget.file_url,
      size_bytes: file.size,
    });

    if (
      createResult.status < 200 ||
      createResult.status >= 300 ||
      !createResult.payload.success ||
      !createResult.payload.data
    ) {
      set({
        projectErrorMessage: createResult.payload.message ?? "Uploaded, but unable to save this file in the project.",
      });
      return;
    }

    const newEntry = createResult.payload.data;
    const fileNode = createFileNode(newEntry);

    set((state) => ({
      filesTree: addNode(state.filesTree, parentId ?? "root", fileNode),
      fileContents: {
        ...state.fileContents,
        [String(newEntry.id)]: newEntry.content ?? "",
      },
      savedFileContents: {
        ...state.savedFileContents,
        [String(newEntry.id)]: newEntry.content ?? "",
      },
      snapshotVersions: {
        ...state.snapshotVersions,
        [String(newEntry.id)]: newEntry.snapshot_version ?? 0,
      },
      projectErrorMessage: null,
    }));
  },
  renameProject: async (name) => {
    const { projectId } = get();

    if (!projectId) {
      return false;
    }

    const { status, payload } = await requestApi<{ name: string }>(`/api/projects/${projectId}`, {
      method: "PATCH",
      body: { name },
    });

    if (status < 200 || status >= 300 || !payload.success || !payload.data) {
      set({
        projectErrorMessage: payload.message ?? "Unable to rename this project right now.",
      });
      return false;
    }

    set({
      projectName: payload.data.name,
      projectErrorMessage: null,
    });
    return true;
  },
  renameEntry: async (entryId, name) => {
    const { projectId } = get();

    if (!projectId) {
      return false;
    }

    const { status, payload } = await requestApi<ProjectFileEntry>(`/api/projects/${projectId}/files/${entryId}`, {
      method: "PATCH",
      body: { name },
    });

    if (status < 200 || status >= 300 || !payload.success || !payload.data) {
      set({
        projectErrorMessage: payload.message ?? "Unable to rename this entry right now.",
      });
      return false;
    }

    const renamedEntry = payload.data;

    set((state) => ({
      filesTree: updateNode(state.filesTree, entryId, (node) => ({
        ...node,
        name: renamedEntry.name,
      })),
      openFiles:
        renamedEntry.type === "file"
          ? renameOpenFiles(state.openFiles, entryId, renamedEntry.name)
          : state.openFiles,
      projectErrorMessage: null,
    }));
    return true;
  },
  moveEntry: async (entryId, parentId) => {
    const { projectId } = get();

    if (!projectId) {
      return false;
    }

    const { status, payload } = await requestApi<ProjectFileEntry>(`/api/projects/${projectId}/files/${entryId}`, {
      method: "PATCH",
      body: { parent_id: parentId ? Number(parentId) : null },
    });

    if (status < 200 || status >= 300 || !payload.success || !payload.data) {
      set({
        projectErrorMessage: payload.message ?? "Unable to move this entry right now.",
      });
      return false;
    }

    set((state) => ({
      filesTree: moveNode(state.filesTree, entryId, parentId ?? "root"),
      projectErrorMessage: null,
    }));
    return true;
  },
  deleteEntry: async (entryId) => {
    const { projectId, filesTree } = get();

    if (!projectId) {
      return false;
    }

    const deletedEntryIds = new Set(collectDescendantIds(filesTree, entryId));
    if (deletedEntryIds.size === 0) {
      return false;
    }

    const { status, payload } = await requestApi<null>(`/api/projects/${projectId}/files/${entryId}`, {
      method: "DELETE",
    });

    if (status < 200 || status >= 300 || !payload.success) {
      set({
        projectErrorMessage: payload.message ?? "Unable to delete this entry right now.",
      });
      return false;
    }

    set((state) => {
      const nextOpenFiles = state.openFiles.filter((file) => !deletedEntryIds.has(file.id));
      const isActiveFileDeleted = state.activeFileId ? deletedEntryIds.has(state.activeFileId) : false;

      return {
        filesTree: deleteNode(state.filesTree, entryId),
        openFiles: nextOpenFiles,
        activeFileId: isActiveFileDeleted ? (nextOpenFiles.at(-1)?.id ?? null) : state.activeFileId,
        fileContents: removeFileContents(state.fileContents, deletedEntryIds),
        savedFileContents: removeFileContents(state.savedFileContents, deletedEntryIds),
        snapshotVersions: removeSnapshotVersions(state.snapshotVersions, deletedEntryIds),
        projectErrorMessage: null,
      };
    });
    return true;
  },
  createUntitledFile: async () => {
    await get().createEntry(null, "file", getDefaultEntryName(get().filesTree, "file"));
  },
  closeFile: (fileId) =>
    set((state) => {
      const index = state.openFiles.findIndex((file) => file.id === fileId);
      if (index < 0) {
        return state;
      }

      const nextOpenFiles = state.openFiles.filter((file) => file.id !== fileId);
      let nextActiveFileId = state.activeFileId;

      if (state.activeFileId === fileId) {
        if (nextOpenFiles.length === 0) {
          nextActiveFileId = null;
        } else {
          const fallbackIndex = Math.max(0, index - 1);
          nextActiveFileId = nextOpenFiles[fallbackIndex]?.id ?? nextOpenFiles[0].id;
        }
      }

      return {
        openFiles: nextOpenFiles,
        activeFileId: nextActiveFileId,
      };
    }),
  setActiveFile: (fileId) => set({ activeFileId: fileId }),
  setActiveFileContent: (value) =>
    set((state) => {
      if (!state.activeFileId) {
        return state;
      }

      return {
        fileContents: {
          ...state.fileContents,
          [state.activeFileId]: value,
        },
      };
    }),
  setFileContent: (fileId, value) =>
    set((state) => ({
      fileContents: {
        ...state.fileContents,
        [fileId]: value,
      },
    })),
  setFileSnapshotVersion: (fileId, version) =>
    set((state) => ({
      snapshotVersions: {
        ...state.snapshotVersions,
        [fileId]: version,
      },
    })),
  saveActiveFile: async () => {
    const { activeFileId } = get();
    return activeFileId ? get().saveFile(activeFileId) : false;
  },
  // Saves any file, not just the open one. Switching tabs does not persist, so
  // several files can be dirty at once -- which for a multi-file document is
  // the normal case, not an edge one.
  saveFile: async (fileId) => {
    const { fileContents, savedFileContents, snapshotVersions, projectId } = get();
    if (!projectId || !fileId) {
      return false;
    }

    const content = fileContents[fileId] ?? "";
    const savedContent = savedFileContents[fileId] ?? "";
    const baseVersion = snapshotVersions[fileId] ?? 0;

    if (content === savedContent) {
      return true;
    }

    // One full-range replacement rather than the editor's own incremental
    // ranges. base_version proves the server still holds savedContent -- it is
    // written from the same response that set this version -- so replacing
    // exactly that span is correct by construction.
    //
    // The incremental path was not: a change was recorded against whichever
    // file was active when the editor reported it, so an offset computed in one
    // document could be replayed against another. Any file that happened to
    // collect one was then stuck rejecting every save with "Invalid editor
    // change range", and no amount of retrying cleared it.
    const { status, payload } = await postApi<{
      content: string;
      version: number;
    }>(`/api/projects/${projectId}/files/${fileId}/snapshots`, {
      base_version: baseVersion,
      changes: [{ range_offset: 0, range_length: savedContent.length, text: content }],
    });

    if (status < 200 || status >= 300 || !payload.success || !payload.data) {
      set({
        projectErrorMessage: payload.message ?? "Unable to save this file right now.",
      });
      return false;
    }

    set((state) => ({
      fileContents: {
        ...state.fileContents,
        [fileId]: payload.data?.content ?? content,
      },
      savedFileContents: {
        ...state.savedFileContents,
        [fileId]: payload.data?.content ?? content,
      },
      snapshotVersions: {
        ...state.snapshotVersions,
        [fileId]: payload.data?.version ?? baseVersion,
      },
      projectErrorMessage: null,
    }));

    return true;
  },
  // Every file whose buffer has drifted from what the server holds. Sequential
  // on purpose: each save reads the version it is based on out of the store, so
  // two in flight at once would race for the same base and one would 409.
  saveDirtyFiles: async () => {
    const { fileContents, savedFileContents } = get();
    const dirty = Object.keys(fileContents).filter(
      (fileId) => fileContents[fileId] !== (savedFileContents[fileId] ?? ""),
    );

    let allSaved = true;
    for (const fileId of dirty) {
      if (!(await get().saveFile(fileId))) {
        allSaved = false;
      }
    }

    return allSaved;
  },
  cutSelection: async () => {
    const editor = get().editorInstance;
    if (!editor) {
      return;
    }
    await editor.getAction("editor.action.clipboardCutAction")?.run();
  },
  copySelection: async () => {
    const editor = get().editorInstance;
    if (!editor) {
      return;
    }
    await editor.getAction("editor.action.clipboardCopyAction")?.run();
  },
  pasteSelection: async () => {
    const editor = get().editorInstance;
    if (!editor) {
      return;
    }

    try {
      const text = await navigator.clipboard.readText();
      get().insertSnippet(text);
    } catch {
      await editor.getAction("editor.action.clipboardPasteAction")?.run();
    }
  },
  insertSnippet: (textToInsert) => {
    const editor = get().editorInstance;
    if (!editor) {
      return;
    }

    const selection = editor.getSelection();
    if (!selection) {
      return;
    }

    editor.executeEdits("insert-snippet", [
      {
        range: selection,
        text: textToInsert,
        forceMoveMarkers: true,
      },
    ]);
    editor.focus();
  },
}));
