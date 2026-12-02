"use client";

import { ArrowUp, Eye, Loader2, RefreshCw, Wand2, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useQuickEditHook } from "@/app/project/[id]/use-quick-edit-hook";

export type SelectionPopupState = {
  show: boolean;
  x: number;
  y: number;
  text: string;
};

type SelectionAction = "Proof read" | "Rewrite" | "Improve";

type SelectionActionPopupProps = {
  popup: SelectionPopupState;
  prompt: string;
  setPrompt: (value: string) => void;
  onSubmitPrompt: () => void;
  onSelectAction: (action: SelectionAction) => void;
};

/**
 * Everything a quick edit has to say, said here.
 *
 * The progress, the cancel and the refusal all render at the selection rather
 * than in the floating chat box: the chat starts agent runs and opens the side
 * panel, which a one-shot rewrite has no business doing. Reading the store
 * directly keeps that out of the editor panel's props -- the popup is the only
 * surface this path has.
 */
export function SelectionActionPopup({
  popup,
  prompt,
  setPrompt,
  onSubmitPrompt,
  onSelectAction,
}: SelectionActionPopupProps) {
  const busy = useQuickEditHook((state) => state.busy);
  const message = useQuickEditHook((state) => state.message);
  const cancel = useQuickEditHook((state) => state.cancel);
  const clearMessage = useQuickEditHook((state) => state.clearMessage);

  if (!popup.show) {
    return null;
  }

  const frame =
    "fixed z-30 w-64 overflow-hidden rounded-xl border bg-popover text-popover-foreground shadow-xl";
  const position = { top: popup.y, left: popup.x };

  if (busy) {
    return (
      <div className={frame} style={position}>
        <div className="flex items-center gap-2 p-2">
          <Loader2 className="size-4 shrink-0 animate-spin text-primary" />
          <span role="status" className="min-w-0 flex-1 truncate text-sm text-muted-foreground">
            Rewriting selection...
          </span>
          <Button
            size="icon"
            variant="ghost"
            aria-label="Cancel the quick edit"
            className="size-7 shrink-0 text-muted-foreground hover:text-foreground"
            onClick={cancel}
          >
            <X className="size-4" />
          </Button>
        </div>
      </div>
    );
  }

  return (
    <div className={frame} style={position}>
      {message ? (
        <div className="flex items-start gap-2 border-b border-border/50 bg-destructive/10 p-2">
          <p role="alert" className="min-w-0 flex-1 text-sm text-destructive">
            {message}
          </p>
          <Button
            size="icon"
            variant="ghost"
            aria-label="Dismiss the quick edit error"
            className="size-6 shrink-0 text-destructive hover:text-destructive"
            onClick={clearMessage}
          >
            <X className="size-3.5" />
          </Button>
        </div>
      ) : null}

      <div className="border-b border-border/50 bg-muted/30 p-2">
        <div className="relative flex items-center">
          <input
            type="text"
            placeholder="Enter prompt"
            className="h-8 w-full bg-transparent pr-8 text-sm outline-none"
            value={prompt}
            onChange={(event) => setPrompt(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                onSubmitPrompt();
              }
            }}
          />
          <Button
            size="icon"
            variant="ghost"
            className="absolute right-0 size-8 text-muted-foreground hover:text-foreground"
            onClick={onSubmitPrompt}
          >
            <ArrowUp className="size-4" />
          </Button>
        </div>
      </div>
      <div className="flex flex-col gap-0.5 p-1">
        <Button
          variant="ghost"
          className="h-9 justify-start px-2 text-sm font-normal text-muted-foreground hover:text-foreground"
          onClick={() => onSelectAction("Proof read")}
        >
          <Eye className="mr-2 size-4" />
          Proof read
        </Button>
        <Button
          variant="ghost"
          className="h-9 justify-start px-2 text-sm font-normal text-muted-foreground hover:text-foreground"
          onClick={() => onSelectAction("Rewrite")}
        >
          <RefreshCw className="mr-2 size-4" />
          Rewrite
        </Button>
        <Button
          variant="ghost"
          className="h-9 justify-start px-2 text-sm font-normal text-muted-foreground hover:text-foreground"
          onClick={() => onSelectAction("Improve")}
        >
          <Wand2 className="mr-2 size-4" />
          Improve
        </Button>
      </div>
    </div>
  );
}
