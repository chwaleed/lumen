import { describe, expect, it } from "bun:test";
import { groupSteps, type AgentStep } from "@/app/project/[id]/use-agent-hook";

function step(overrides: Partial<AgentStep> = {}): AgentStep {
  return {
    seq: 1,
    node: "plan",
    iteration: 1,
    tool_name: null,
    summary: null,
    message: null,
    error: null,
    duration_ms: 120,
    cost_microdollars: 0,
    created_at: "2026-12-02T10:00:00Z",
    ...overrides,
  };
}

describe("groupSteps", () => {
  it("hangs every tool call of one iteration off that iteration's message", () => {
    // The shape a real run produced: one plan, then two edits under it. Two
    // rows per turn would read as a log rather than a conversation.
    const turns = groupSteps([
      step({ seq: 7, node: "plan", iteration: 3, message: "Fixing both headings." }),
      step({ seq: 8, node: "tool", iteration: 3, tool_name: "edit_file", summary: "main.tex" }),
      step({ seq: 9, node: "tool", iteration: 3, tool_name: "edit_file", summary: "intro.tex" }),
    ]);

    expect(turns).toHaveLength(1);
    expect(turns[0].message).toBe("Fixing both headings.");
    expect(turns[0].calls.map((call) => call.seq)).toEqual([8, 9]);
  });

  it("starts a new turn for the next iteration", () => {
    const turns = groupSteps([
      step({ seq: 1, node: "plan", iteration: 1, message: "Reading the file." }),
      step({ seq: 2, node: "tool", iteration: 1, tool_name: "read_file" }),
      step({ seq: 3, node: "plan", iteration: 2, message: "Now the edit." }),
      step({ seq: 4, node: "tool", iteration: 2, tool_name: "edit_file" }),
    ]);

    expect(turns.map((turn) => turn.message)).toEqual(["Reading the file.", "Now the edit."]);
    expect(turns.map((turn) => turn.calls.length)).toEqual([1, 1]);
  });

  it("keeps a turn that called nothing", () => {
    const turns = groupSteps([
      step({ seq: 1, node: "plan", iteration: 1, message: "Nothing to change here." }),
    ]);

    expect(turns).toHaveLength(1);
    expect(turns[0].calls).toEqual([]);
  });

  it("carries a failed call through as data rather than dropping it", () => {
    const turns = groupSteps([
      step({ seq: 1, node: "plan", iteration: 1, message: "Compiling." }),
      step({
        seq: 2,
        node: "tool",
        iteration: 1,
        tool_name: "compile",
        error: "Undefined control sequence.",
      }),
    ]);

    // The panel renders this one as failed; silently blank is the bug.
    expect(turns[0].calls[0].error).toBe("Undefined control sequence.");
  });

  it("leaves observe steps out of the chat entirely", () => {
    // They carry iteration and token accounting and no text, so a bubble each
    // would be a blank message per iteration.
    const turns = groupSteps([
      step({ seq: 1, node: "plan", iteration: 1, message: "Reading." }),
      step({ seq: 2, node: "tool", iteration: 1, tool_name: "read_file" }),
      step({ seq: 3, node: "observe", iteration: 1 }),
      step({ seq: 4, node: "plan", iteration: 2, message: "Editing." }),
    ]);

    expect(turns).toHaveLength(2);
    expect(turns.some((turn) => turn.node === "observe")).toBe(false);
  });

  it("gives a tool call with no message before it a group of its own", () => {
    const turns = groupSteps([
      step({ seq: 1, node: "tool", iteration: 1, tool_name: "outline", summary: "1 heading" }),
    ]);

    expect(turns).toHaveLength(1);
    expect(turns[0].message).toBeNull();
    expect(turns[0].calls).toHaveLength(1);
  });

  it("keeps finalise as the closing turn, adopting nothing", () => {
    const turns = groupSteps([
      step({ seq: 1, node: "plan", iteration: 2, message: "Last edit." }),
      step({ seq: 2, node: "tool", iteration: 2, tool_name: "edit_file" }),
      step({ seq: 3, node: "finalise", iteration: 2, message: "Tightened both chapters." }),
    ]);

    expect(turns).toHaveLength(2);
    expect(turns[1].node).toBe("finalise");
    expect(turns[1].calls).toEqual([]);
  });

  it("holds an empty transcript", () => {
    expect(groupSteps([])).toEqual([]);
  });
});
