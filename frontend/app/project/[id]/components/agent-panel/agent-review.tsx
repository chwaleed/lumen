"use client";

import { useState } from "react";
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

/**
 * The file the review should open once `path` has been decided or skipped.
 *
 * Read against the pending list as it stands *before* the decision lands, so
 * the answer is the next file still awaiting approval. Null when `path` is the
 * last one, or is not pending at all.
 */
export function nextPendingPath(pending: AgentFileDiff[], path: string) {
  const index = pending.findIndex((file) => file.path === path);
  return index === -1 ? null : pending[index + 1]?.path ?? null;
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

  /**
   * Which pending file is open, as a pointer rather than a scroll position.
   *
   * Auto-scrolling was the other option and is worse on both counts that
   * matter. The panel is a 260px sidebar inside a Radix scroll viewport, so a
   * file's diff is usually taller than the viewport: scrolling the next row to
   * the top still leaves the user looking at a wall of diffs and deciding
   * which one is theirs, which is the hunt we were asked to remove, not a
   * flow. And scroll position is invisible to assertions and to screen
   * readers, whereas "this row is the one with the buttons" is a fact in the
   * DOM. So the list collapses to one line per file and exactly one of them
   * is expanded.
   *
   * Null means "whatever is first in the queue", which is also the state after
   * a decision lands on the last file. Deriving the fallback instead of
   * seeding state keeps this correct across the diff refetch that every
   * accept and reject triggers -- a stored index would point at a row that no
   * longer exists.
   */
  const [focusedPath, setFocusedPath] = useState<string | null>(null);
  const focused = pending.find((file) => file.path === focusedPath) ?? pending[0] ?? null;

  /**
   * Hands the review to the next file still awaiting approval.
   *
   * Computed against the *current* pending list, before the server has marked
   * this one settled: the next entry after it is the file the user should see,
   * and once the refetch drops the decided file the pointer is already aimed
   * at the right row. Falling off the end sets null, which the fallback above
   * turns into "first still pending" -- so skipping cycles rather than
   * dead-ending, and a decision on the last file leaves nothing focused.
   */
  function advanceFrom(path: string) {
    setFocusedPath(nextPendingPath(pending, path));
  }

  function decide(decision: (paths?: string[]) => void, path: string) {
    advanceFrom(path);
    decision([path]);
  }

  const applied = files.filter((file) => file.status === "applied").length;
  const rejected = files.filter((file) => file.status === "rejected").length;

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
          {/* Accept-all is still the default action: most runs are accepted
              whole, and the per-file queue below exists for the ones that are
              not. */}
          <Button size="sm" className="flex-1" disabled={disabled} onClick={() => onAccept()}>
            Accept all
          </Button>
          <Button size="sm" variant="ghost" disabled={disabled} onClick={() => onReject()}>
            Reject all
          </Button>
        </div>
      ) : null}

      {/* Where the user is in the queue. Without it, one expanded row among
          eight collapsed ones reads as an arbitrary selection rather than
          progress through a list. */}
      {awaitingReview && pending.length > 0 ? (
        <p aria-live="polite" className="text-xs text-muted-foreground">
          {pending.length} {pending.length === 1 ? "file" : "files"} left to review.
        </p>
      ) : null}

      {/* The review is over: no pending file means there is nothing to decide,
          so this closes the run out instead of leaving an expanded row with
          disabled buttons on it. The model's own prose summary sits above,
          rendered by the panel; this is the ledger of what actually landed. */}
      {files.length > 0 && !focused ? (
        <p className="text-xs text-muted-foreground">
          Review complete: {applied} applied, {rejected} rejected.
        </p>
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
            focused={file.path === focused?.path}
            disabled={disabled || !awaitingReview}
            onSkip={pending.length > 1 ? () => advanceFrom(file.path) : undefined}
            onAccept={() => decide(onAccept, file.path)}
            onReject={() => decide(onReject, file.path)}
          />
        ))}
      </ul>
    </section>
  );
}
