export type SidebarTab = "files" | "ai";

export type SidebarProps = {
  activeSidebarTab: SidebarTab | string;
  sidebarOpen: boolean;
  /**
   * "docked" sits in a resizable panel and takes its width from it.
   * "overlay" floats above the editor, which is what small screens get.
   */
  layout?: "docked" | "overlay";
  projectName: string;
  files: FileNode[];
  /**
   * The file the editor is showing, so the tree can mark it.
   *
   * Passed in rather than read from the store: nothing under `components/` is
   * allowed to import the project route's hook, and this sidebar is shared.
   */
  activeFileId: string | null;
  /**
   * The "ai" tab's body. Passed in because the agent panel is page-specific
   * (it sits on the project route's store) and this sidebar is shared.
   */
  aiTab?: React.ReactNode;
  setSidebarOpen: (open: boolean) => void;
  onOpenFile: (file: FileNode) => void;
  onCreateEntry: (parentId: string | null, type: FileNode["type"], name: string) => Promise<void>;
  onUploadFile: (parentId: string | null, file: File) => Promise<void>;
  onRenameEntry: (entryId: string, name: string) => Promise<boolean>;
  onMoveEntry: (entryId: string, parentId: string | null) => Promise<boolean>;
  onDeleteEntry: (entryId: string) => Promise<boolean>;
  onRenameProject: (name: string) => Promise<boolean>;
};

export type PendingCreateEntry = {
  parentId: string;
  type: FileNode["type"];
  name: string;
};

export type FileNode = {
  id: string;
  name: string;
  type: "file" | "folder";
  mimeType?: string | null;
  fileUrl?: string | null;
  children?: FileNode[];
  isOpen?: boolean;
};
