import { describe, expect, it } from "bun:test";
import { nextPendingPath } from "@/app/project/[id]/components/agent-panel/agent-review";
import type { AgentFileDiff } from "@/app/project/[id]/use-agent-hook";

function file(path: string, overrides: Partial<AgentFileDiff> = {}): AgentFileDiff {
  return {
    path,
    op: "edit",
    status: "pending",
    preview_content: "",
    conflicted: false,
    drifted: false,
    ...overrides,
  };
}

/**
 * The pointer that makes per-file review a flow: accepting one file hands the
 * review straight to the next one still awaiting approval.
 *
 * Every case is read against the pending list as it stands *before* the
 * decision lands, which is what the component has on hand when the click
 * happens -- the refetched diff arrives later.
 */
describe("nextPendingPath", () => {
  const pending = [file("main.tex"), file("chapters/intro.tex"), file("chapters/method.tex")];

  it("hands the review to the next file awaiting approval", () => {
    expect(nextPendingPath(pending, "main.tex")).toBe("chapters/intro.tex");
    expect(nextPendingPath(pending, "chapters/intro.tex")).toBe("chapters/method.tex");
  });

  it("returns null on the last file, which ends the review", () => {
    // Null is what closes the run out: the component's fallback finds nothing
    // still pending, so it shows the outcome instead of an expanded row.
    expect(nextPendingPath(pending, "chapters/method.tex")).toBeNull();
  });

  it("returns null for a file that is not pending", () => {
    // A double click on Accept, or a row already settled by the sweeper. The
    // fallback then re-aims at the head of the queue rather than at a row
    // that no longer takes a decision.
    expect(nextPendingPath(pending, "chapters/results.tex")).toBeNull();
    expect(nextPendingPath([], "main.tex")).toBeNull();
  });

  it("steps over a conflicted file rather than stopping on it", () => {
    // Conflicted files stay pending forever -- accept would refuse them -- so
    // they keep their place in the queue and Skip is what gets past them. A
    // queue that silently dropped them would make rejecting one impossible.
    const withConflict = [
      file("main.tex"),
      file("chapters/intro.tex", { conflicted: true }),
      file("chapters/method.tex"),
    ];

    expect(nextPendingPath(withConflict, "main.tex")).toBe("chapters/intro.tex");
    expect(nextPendingPath(withConflict, "chapters/intro.tex")).toBe("chapters/method.tex");
  });
});
