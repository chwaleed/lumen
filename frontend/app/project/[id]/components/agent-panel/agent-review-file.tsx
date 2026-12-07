"use client";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import type { AgentFileDiff } from "@/app/project/[id]/use-agent-hook";

type AgentReviewFileProps = {
  file: AgentFileDiff;
  /**
   * The one file under review. Only this row carries its diff and its
   * actions; every other row stays a single line, so the list reads as a
   * position in a queue rather than a wall of diffs to hunt through.
   */
  focused: boolean;
  disabled: boolean;
  /**
   * Moves past this file without deciding it. Absent when nothing else is
   * pending, and the only way past a conflicted file that the user does not
   * want to reject outright.
   */
  onSkip?: () => void;
  onAccept: () => void;
  onReject: () => void;
};

/**
 * One file in the review, with its own accept and reject.
 *
 * Two flags are shown very differently on purpose:
 *
 * - `conflicted` -- the base moved under the agent, so accept would refuse it.
 *   Called out, and this row's Accept is disabled rather than silently failing.
 * - `drifted` -- read-set drift. **A warning, not a blocker** (design.md §13):
 *   Accept stays enabled, because the agent having read a file that later
 *   changed does not make the edit wrong.
 *
 * The conflict is badged even when the row is collapsed: it is the one flag
 * that changes what the user can do with the file, so it must be legible
 * before they get to it.
 */
export function AgentReviewFile({
  file,
  focused,
  disabled,
  onSkip,
  onAccept,
  onReject,
}: AgentReviewFileProps) {
  const settled = file.status === "applied" || file.status === "rejected";

  return (
    <li
      data-agent-file={file.path}
      data-agent-file-focused={focused ? "true" : undefined}
      className={`space-y-1.5 rounded-lg border bg-muted/20 p-2 ${
        focused ? "border-primary/50" : "border-border"
      }`}
    >
      <div className="flex items-center gap-1.5">
        <span className="truncate font-mono text-xs text-foreground" title={file.path}>
          {file.path}
        </span>
        <Badge variant="outline" className="shrink-0">
          {file.op}
        </Badge>
        {settled ? (
          <Badge variant="secondary" className="shrink-0">
            {file.status}
          </Badge>
        ) : null}
        {file.conflicted && !settled ? (
          <Badge variant="destructive" className="shrink-0">
            conflict
          </Badge>
        ) : null}
      </div>

      {focused ? (
        <>
          {file.conflicted ? (
            <p className="text-xs text-destructive">
              Conflicted: this file changed since the agent read it, so these edits no longer
              apply cleanly.
            </p>
          ) : null}

          {file.drifted ? (
            <p className="text-xs text-muted-foreground">
              Warning: a file the agent read has changed since. You can still accept this.
            </p>
          ) : null}

          {file.preview_content ? (
            <pre className="max-h-48 overflow-auto rounded border border-border bg-background p-2 font-mono text-[0.7rem] leading-relaxed text-foreground">
              {file.preview_content}
            </pre>
          ) : null}

          {settled ? null : (
            <div className="flex gap-1.5">
              <Button
                size="xs"
                variant="outline"
                disabled={disabled || file.conflicted}
                onClick={onAccept}
              >
                Accept
              </Button>
              <Button size="xs" variant="ghost" disabled={disabled} onClick={onReject}>
                Reject
              </Button>
              {onSkip ? (
                <Button size="xs" variant="ghost" disabled={disabled} onClick={onSkip}>
                  Skip
                </Button>
              ) : null}
            </div>
          )}
        </>
      ) : null}
    </li>
  );
}
