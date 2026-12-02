"use client";

import { Undo2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import type { AgentFileDiff, AgentTask } from "@/app/project/[id]/use-agent-hook";
import { AgentReviewFile } from "./agent-review-file";

type AgentReviewProps = {
  task: AgentTask;
  files: AgentFileDiff[];
  disabled: boolean;
  onAccept: (paths?: string[]) => void;
  onReject: (paths?: string[]) => void;
  onUndo: () => void;
};

/**
 * Review expiry, spelled out.
 *
 * The Phase 4 sweeper auto-rejects a task that sits past `review_expires_at`,
 * and §13 asks for that to be surfaced so it is not a surprise.
 */
function formatExpiry(value: string) {
  return new Date(value).toLocaleString();
}

export function AgentReview({
  task,
  files,
  disabled,
  onAccept,
  onReject,
  onUndo,
}: AgentReviewProps) {
  const awaitingReview = task.status === "awaiting_review";
  const pending = files.filter((file) => file.status === "pending");

  return (
    <section aria-label="Agent review" className="space-y-2">
      {awaitingReview && task.review_expires_at ? (
        <p className="text-xs text-muted-foreground">
          Unreviewed changes are rejected automatically after{" "}
          {formatExpiry(task.review_expires_at)}.
        </p>
      ) : null}

      {awaitingReview && pending.length > 0 ? (
        <div className="flex gap-1.5">
          {/* Accept-all is the default action: most runs are accepted whole,
              and per-file accept exists for the ones that are not. */}
          <Button size="sm" className="flex-1" disabled={disabled} onClick={() => onAccept()}>
            Accept all
          </Button>
          <Button size="sm" variant="ghost" disabled={disabled} onClick={() => onReject()}>
            Reject all
          </Button>
        </div>
      ) : null}

      {task.undo_available ? (
        <Button size="sm" variant="outline" className="w-full" disabled={disabled} onClick={onUndo}>
          <Undo2 className="size-3.5" />
          Undo these changes
        </Button>
      ) : null}

      <ul className="space-y-2">
        {files.map((file) => (
          <AgentReviewFile
            key={file.path}
            file={file}
            disabled={disabled || !awaitingReview}
            onAccept={() => onAccept([file.path])}
            onReject={() => onReject([file.path])}
          />
        ))}
      </ul>
    </section>
  );
}
