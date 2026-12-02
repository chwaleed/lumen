"use client";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import type { AgentFileDiff } from "@/app/project/[id]/use-agent-hook";

type AgentReviewFileProps = {
  file: AgentFileDiff;
  disabled: boolean;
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
 */
export function AgentReviewFile({ file, disabled, onAccept, onReject }: AgentReviewFileProps) {
  const settled = file.status === "applied" || file.status === "rejected";

  return (
    <li
      data-agent-file={file.path}
      className="space-y-1.5 rounded-lg border border-border bg-muted/20 p-2"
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
      </div>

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
        </div>
      )}
    </li>
  );
}
