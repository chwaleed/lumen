import { beforeEach, describe, expect, it } from "bun:test";
import {
  axiosRequest,
  requestedUrls,
  resetAxiosMock,
  respondInOrderWithApi,
  respondWithApi,
} from "../support/axios-mock";
import {
  activityLine,
  haltNotice,
  formatDuration,
  holdsActiveSlot,
  isInFlight,
  POLL_BACKOFF_MS,
  POLL_DEADLINE_MS,
  useAgentHook,
  type AgentConversation,
  type AgentFileDiff,
  type AgentStep,
  type AgentTask,
} from "@/app/project/[id]/use-agent-hook";
import { useProjectEditorHook } from "@/app/project/[id]/use-project-editor-hook";

const ORIGINAL_BACKOFF = [...POLL_BACKOFF_MS];
const ORIGINAL_DEADLINE = POLL_DEADLINE_MS.value;
const AGENT_INITIAL = useAgentHook.getState();
const EDITOR_INITIAL = useProjectEditorHook.getState();

function task(overrides: Partial<AgentTask> = {}): AgentTask {
  return {
    id: 11,
    status: "queued",
    mode: "review",
    model: "claude-opus-5",
    prompt: "Tighten chapter 2.",
    conversation_id: 3,
    iterations_used: 0,
    max_iterations: 25,
    compiles_used: 0,
    max_compiles: 20,
    tokens_used: 0,
    max_tokens: 2_000_000,
    costly: false,
    halt_reason: null,
    summary: null,
    review_expires_at: null,
    undo_available: false,
    created_at: "2026-12-02T10:00:00Z",
    started_at: null,
    finished_at: null,
    ...overrides,
  };
}

function step(overrides: Partial<AgentStep> = {}): AgentStep {
  return {
    seq: 1,
    node: "plan",
    iteration: 1,
    tool_name: null,
    summary: null,
    message: "Reading the file first.",
    error: null,
    duration_ms: 2140,
    created_at: "2026-12-02T10:00:01Z",
    ...overrides,
  };
}

function file(overrides: Partial<AgentFileDiff> = {}): AgentFileDiff {
  return {
    path: "chapters/intro.tex",
    op: "edit",
    status: "pending",
    preview_content: "\\section{Intro}",
    conflicted: false,
    drifted: false,
    ...overrides,
  };
}

function noSteps() {
  return { status: 200, success: true, data: { steps: [], total: 0 } };
}

/** One expanded tool row's payload, as the detail route ships it. */
const DETAIL = {
  tool_input: { path: "main.tex" },
  tool_output: { ok: true },
  message: "Renamed the section.",
  payload_pruned: false,
};

function conversation(overrides: Partial<AgentConversation> = {}): AgentConversation {
  return {
    id: 3,
    title: "Tighten chapter 2.",
    created_at: "2026-12-02T10:00:00Z",
    updated_at: "2026-12-02T10:00:00Z",
    ...overrides,
  };
}

/**
 * The POST a fresh composer makes before its first message.
 *
 * Every submit from a composer with no thread open starts one, so every
 * submit flow below begins with this rather than with the task itself.
 */
function startsThread() {
  return { status: 201, success: true, data: conversation() };
}

describe("useAgentHook", () => {
  beforeEach(() => {
    resetAxiosMock();
    // Both this store and the axios mock are module singletons.
    useAgentHook.setState(AGENT_INITIAL, true);
    // So is the editor store, which accept and undo now re-read through. A
    // leftover `projectId` would make the sync fire in tests that never set
    // one up, consuming a queued response and shifting every later mock.
    useProjectEditorHook.setState(EDITOR_INITIAL, true);
    // Keep the suite fast: the real backoff starts at 800ms.
    POLL_BACKOFF_MS.splice(0, POLL_BACKOFF_MS.length, ...ORIGINAL_BACKOFF.map(() => 1));
    POLL_DEADLINE_MS.value = ORIGINAL_DEADLINE;
  });

  it("defaults to review mode", () => {
    // An agent that silently rewrites a thesis is not a good first impression.
    expect(useAgentHook.getState().mode).toBe("review");
  });

  it("defaults to the capable model", () => {
    // Quietly starting people on the cheapest model would make the agent look
    // worse than it is. Kept in step with DEFAULT_MODEL in the backend catalog.
    expect(useAgentHook.getState().model).toBe("claude-opus-5");
  });

  it("sends the picked model with the message, not the default", async () => {
    // The whole point of the picker: a value that is stored and then never
    // sent looks identical in the store and is a silent no-op on the wire.
    respondInOrderWithApi([
      startsThread(),
      { status: 201, success: true, data: task({ model: "claude-haiku-4-5" }) },
    ]);
    useAgentHook.setState({ prompt: "Shorten the abstract." });

    useAgentHook.getState().setModel("claude-haiku-4-5");
    await useAgentHook.getState().submit("7");

    // The message POST, not the thread POST before it or the polls after it.
    const sent = axiosRequest.mock.calls
      .map((call) => call?.[0]?.data as Record<string, unknown> | undefined)
      .find((body) => body?.prompt !== undefined);
    expect(sent?.model).toBe("claude-haiku-4-5");
  });

  it("puts the composer back on the model a reopened message used", async () => {
    // Mid-thread, jumping back to the default would also drop the prompt cache
    // the previous turns built up -- the switch is not free.
    respondInOrderWithApi([
      { status: 200, success: true, data: { steps: [], total: 0 } },
      { status: 200, success: true, data: { files: [] } },
    ]);
    // Reopening goes through the cached task list, so no request is needed to
    // find the message -- only to fetch the transcript it did not have.
    useAgentHook.setState({
      tasks: [task({ status: "completed", conversation_id: 42, model: "claude-sonnet-5" })],
    });

    await useAgentHook.getState().openConversation("7", 42);

    expect(useAgentHook.getState().model).toBe("claude-sonnet-5");
  });

  it("polls a submitted run through to awaiting_review and loads the diff", async () => {
    respondInOrderWithApi([
      startsThread(),
      { status: 201, success: true, data: task({ status: "queued" }) },
      { status: 200, success: true, data: task({ status: "running", iterations_used: 1 }) },
      { status: 200, success: true, data: { steps: [step()], total: 1 } },
      {
        status: 200,
        success: true,
        data: task({
          status: "awaiting_review",
          iterations_used: 3,
          compiles_used: 1,
          review_expires_at: "2026-12-04T17:38:16Z",
        }),
      },
      { status: 200, success: true, data: { steps: [step({ seq: 2, node: "act" })], total: 2 } },
      { status: 200, success: true, data: { files: [file()] } },
    ]);

    useAgentHook.getState().setPrompt("Tighten chapter 2.");
    await useAgentHook.getState().submit("7");

    const state = useAgentHook.getState();
    expect(state.task?.status).toBe("awaiting_review");
    expect(state.steps[11]?.map((row) => row.seq)).toEqual([1, 2]);
    expect(state.files).toHaveLength(1);
    // The prompt box is cleared on submit, not on completion.
    expect(state.prompt).toBe("");
  });

  it("keeps running totals from the task rather than counting steps itself", async () => {
    respondInOrderWithApi([
      startsThread(),
      { status: 201, success: true, data: task() },
      {
        status: 200,
        success: true,
        data: task({
          status: "completed",
          iterations_used: 4,
          compiles_used: 2,
          tokens_used: 9400,
        }),
      },
      noSteps(),
    ]);

    useAgentHook.getState().setPrompt("Fix the bibliography.");
    await useAgentHook.getState().submit("7");

    const task_ = useAgentHook.getState().task;
    expect(task_?.iterations_used).toBe(4);
    expect(task_?.compiles_used).toBe(2);
    // Was a cost assertion until cost left the wire entirely. `tokens_used`
    // keeps the test covering a third counter rather than only the two the
    // panel happens to render side by side.
    expect(task_?.tokens_used).toBe(9400);
  });

  it("stops polling once the run is no longer in flight", async () => {
    respondInOrderWithApi([
      startsThread(),
      { status: 201, success: true, data: task() },
      { status: 200, success: true, data: task({ status: "completed" }) },
      noSteps(),
    ]);

    useAgentHook.getState().setPrompt("Rename the figure labels.");
    await useAgentHook.getState().submit("7");

    // The thread, the POST, one poll, one step page -- and nothing more. A
    // terminal status that is not `awaiting_review` has no diff to fetch.
    expect(axiosRequest.mock.calls.length).toBe(4);
    expect(requestedUrls().some((url) => url.includes("/diff"))).toBe(false);
  });

  it("treats awaiting_review as still holding the slot, but not as in flight", () => {
    // The two are different questions: the project is still locked, yet no
    // further steps are coming, so polling must stop.
    expect(isInFlight("awaiting_review")).toBe(false);
    expect(isInFlight("running")).toBe(true);
    expect(isInFlight("queued")).toBe(true);
    expect(isInFlight("completed")).toBe(false);
  });

  it("pages steps from what it already holds", async () => {
    respondInOrderWithApi([
      startsThread(),
      { status: 201, success: true, data: task() },
      { status: 200, success: true, data: task({ status: "running" }) },
      { status: 200, success: true, data: { steps: [step(), step({ seq: 2 })], total: 2 } },
      { status: 200, success: true, data: task({ status: "completed" }) },
      { status: 200, success: true, data: { steps: [step({ seq: 3 })], total: 3 } },
    ]);

    useAgentHook.getState().setPrompt("Add a results table.");
    await useAgentHook.getState().submit("7");

    const stepUrls = requestedUrls().filter((url) => url.includes("/steps"));
    expect(stepUrls[0]).toContain("offset=0");
    // The transcript is append-only, so the second page asks for what is new.
    expect(stepUrls[1]).toContain("offset=2");
    expect(useAgentHook.getState().steps[11]).toHaveLength(3);
  });

  /**
   * The regression this threading work exists for: a follow-up used to wipe
   * `steps`, so the exchange above it collapsed to a one-line stub the moment
   * the next message was sent.
   */
  it("keeps the earlier message's transcript when a follow-up is sent", async () => {
    useAgentHook.setState({
      conversationId: 42,
      task: task({ id: 11, conversation_id: 42, status: "completed" }),
      tasks: [task({ id: 11, conversation_id: 42, status: "completed" })],
      steps: { 11: [step({ seq: 1, message: "Rewrote the introduction." })] },
      details: { "11:1": { state: "ready", detail: DETAIL } },
    });
    respondInOrderWithApi([
      { status: 201, success: true, data: task({ id: 12, conversation_id: 42 }) },
      { status: 200, success: true, data: task({ id: 12, status: "completed" }) },
      { status: 200, success: true, data: { steps: [step({ seq: 1 })], total: 1 } },
    ]);

    useAgentHook.getState().setPrompt("Now the method chapter.");
    await useAgentHook.getState().submit("7");

    const state = useAgentHook.getState();
    // Both transcripts held, under their own message. Seq 1 of the new run did
    // not overwrite seq 1 of the old one, and neither did its payload cache.
    expect(state.steps[11]?.[0]?.message).toBe("Rewrote the introduction.");
    expect(state.steps[12]).toHaveLength(1);
    expect(state.details["11:1"]).toEqual({ state: "ready", detail: DETAIL });
    // And the new message appended to the thread rather than replacing it.
    expect(state.tasks.map((row) => row.id)).toEqual([12, 11]);
  });

  it("refuses a second submit while a run still holds the slot", async () => {
    useAgentHook.setState({ task: task({ status: "awaiting_review" }), prompt: "again" });

    await useAgentHook.getState().submit("7");

    // The server answers 409 anyway; not asking keeps the panel from flashing
    // an error it already knows the answer to.
    expect(axiosRequest.mock.calls.length).toBe(0);
  });

  it("surfaces a refused submission instead of polling nothing", async () => {
    // A thread already open, so the refusal under test is the task POST's and
    // not the conversation POST's.
    useAgentHook.setState({ conversationId: 3 });
    respondWithApi(429, {
      success: false,
      message: "You have used your agent budget for today.",
      data: null,
    });

    useAgentHook.getState().setPrompt("Rewrite the abstract.");
    await useAgentHook.getState().submit("7");

    const state = useAgentHook.getState();
    expect(state.task).toBeNull();
    expect(state.message).toContain("agent budget");
    expect(state.busy).toBe(false);
  });

  it("does nothing on an empty prompt", async () => {
    useAgentHook.getState().setPrompt("   ");
    await useAgentHook.getState().submit("7");
    expect(axiosRequest.mock.calls.length).toBe(0);
  });

  it("cancels a running run", async () => {
    useAgentHook.setState({ task: task({ status: "running" }) });
    respondWithApi(200, { success: true, data: task({ status: "cancelled" }) });

    await useAgentHook.getState().cancel("7");

    expect(useAgentHook.getState().task?.status).toBe("cancelled");
    expect(requestedUrls()[0]).toBe("/api/projects/7/agent/tasks/11/cancel");
  });

  it("keeps the current status when cancelling is refused", async () => {
    useAgentHook.setState({ task: task({ status: "running" }) });
    respondWithApi(409, { success: false, message: "This run already finished.", data: null });

    await useAgentHook.getState().cancel("7");

    const state = useAgentHook.getState();
    expect(state.task?.status).toBe("running");
    expect(state.message).toContain("already finished");
  });

  it("stops polling a run that a newer one superseded", async () => {
    respondInOrderWithApi([
      startsThread(),
      { status: 201, success: true, data: task({ id: 11 }) },
      { status: 200, success: true, data: task({ id: 11, status: "running" }) },
    ]);

    useAgentHook.getState().setPrompt("Check the citations.");
    const inFlight = useAgentHook.getState().submit("7");

    await new Promise<void>((resolve) => {
      const unsubscribe = useAgentHook.subscribe((state) => {
        if (state.task?.id === 11) {
          unsubscribe();
          resolve();
        }
      });
    });
    useAgentHook.setState({ task: task({ id: 99, status: "running" }) });
    await inFlight;

    // The loop saw a different task id and abandoned its own rather than
    // writing a stale status over the newer run.
    expect(useAgentHook.getState().task?.id).toBe(99);
  });

  it("gives up rather than watching a run for ever", async () => {
    POLL_DEADLINE_MS.value = 0;
    respondInOrderWithApi([
      startsThread(),
      { status: 201, success: true, data: task() },
      { status: 200, success: true, data: task({ status: "running" }) },
    ]);

    useAgentHook.getState().setPrompt("Expand the related work.");
    await useAgentHook.getState().submit("7");

    expect(useAgentHook.getState().message).toContain("Stopped watching");
  });

  it("rides out a dropped poll instead of abandoning the run", async () => {
    respondInOrderWithApi([
      startsThread(),
      { status: 201, success: true, data: task() },
      { status: 502, success: false, message: "Unable to reach the service." },
      { status: 200, success: true, data: task({ status: "completed" }) },
      noSteps(),
    ]);

    useAgentHook.getState().setPrompt("Number the equations.");
    await useAgentHook.getState().submit("7");

    expect(useAgentHook.getState().task?.status).toBe("completed");
    expect(useAgentHook.getState().message).toBeNull();
  });

  it("stops at once when the run is gone", async () => {
    respondInOrderWithApi([
      startsThread(),
      { status: 201, success: true, data: task() },
      { status: 404, success: false, message: "Agent task not found." },
    ]);

    useAgentHook.getState().setPrompt("Fix the margins.");
    await useAgentHook.getState().submit("7");

    expect(useAgentHook.getState().message).toContain("not found");
  });

  describe("review", () => {
    it("re-reads the task and the diff after accepting", async () => {
      useAgentHook.setState({
        task: task({ status: "awaiting_review" }),
        files: [file()],
      });
      respondInOrderWithApi([
        { status: 200, success: true, data: [{ path: "chapters/intro.tex", status: "applied" }] },
        {
          status: 200,
          success: true,
          data: task({ status: "completed", undo_available: true }),
        },
        { status: 200, success: true, data: { files: [file({ status: "applied" })] } },
      ]);

      await useAgentHook.getState().accept("7");

      const state = useAgentHook.getState();
      // The undo affordance exists only because the refreshed task says so.
      expect(state.task?.undo_available).toBe(true);
      expect(state.files[0].status).toBe("applied");
      expect(requestedUrls()[0]).toBe("/api/projects/7/agent/tasks/11/accept");
    });

    it("puts the accepted text into the open document", async () => {
      // The bug this exists for: accept wrote the file on the server and the
      // editor kept showing what it loaded when the project opened. Worse
      // than stale -- `saveFile` diffs against `savedFileContents`, so the
      // next save would have written the old text back over the accepted one.
      useProjectEditorHook.setState({
        projectId: "7",
        fileContents: { "1139": "old text" },
        savedFileContents: { "1139": "old text" },
        openFiles: [{ id: "1139", name: "main.tex", mimeType: "text/x-tex", fileUrl: null }],
        activeFileId: "1139",
      });
      useAgentHook.setState({ task: task({ status: "awaiting_review" }), files: [file()] });

      respondInOrderWithApi([
        { status: 200, success: true, data: [{ path: "main.tex", status: "applied" }] },
        // The project re-read the sync does.
        {
          status: 200,
          success: true,
          data: {
            id: 7,
            name: "P",
            files: [
              { id: 1139, name: "main.tex", type: "file", parent_id: null,
                mime_type: "text/x-tex", file_url: null,
                content: "new text", snapshot_version: 8 },
            ],
          },
        },
        { status: 200, success: true, data: task({ status: "completed" }) },
        { status: 200, success: true, data: { files: [file({ status: "applied" })] } },
      ]);

      await useAgentHook.getState().accept("7");

      const editor = useProjectEditorHook.getState();
      expect(editor.fileContents["1139"]).toBe("new text");
      // Both halves matter: this is the one that stops the next save from
      // clobbering the accepted change.
      expect(editor.savedFileContents["1139"]).toBe("new text");
      expect(editor.snapshotVersions["1139"]).toBe(8);
      // The tab the user was on survives the refresh.
      expect(editor.activeFileId).toBe("1139");
    });

    it("keeps unsaved typing but still moves the save base", async () => {
      // A dirty buffer is the user's work and is not thrown away. The saved
      // base still advances, so their next save diffs against what is
      // actually on disk rather than overwriting it.
      useProjectEditorHook.setState({
        projectId: "7",
        fileContents: { "1139": "my unsaved typing" },
        savedFileContents: { "1139": "old text" },
        openFiles: [{ id: "1139", name: "main.tex", mimeType: "text/x-tex", fileUrl: null }],
        activeFileId: "1139",
      });
      useAgentHook.setState({ task: task({ status: "awaiting_review" }), files: [file()] });

      respondInOrderWithApi([
        { status: 200, success: true, data: [{ path: "main.tex", status: "applied" }] },
        {
          status: 200,
          success: true,
          data: {
            id: 7,
            name: "P",
            files: [
              { id: 1139, name: "main.tex", type: "file", parent_id: null,
                mime_type: "text/x-tex", file_url: null,
                content: "agent text", snapshot_version: 8 },
            ],
          },
        },
        { status: 200, success: true, data: task({ status: "completed" }) },
        { status: 200, success: true, data: { files: [file({ status: "applied" })] } },
      ]);

      await useAgentHook.getState().accept("7");

      const editor = useProjectEditorHook.getState();
      expect(editor.fileContents["1139"]).toBe("my unsaved typing");
      expect(editor.savedFileContents["1139"]).toBe("agent text");
    });

    it("does not re-read the project when a review is rejected", async () => {
      // Reject stages nothing, so the files are byte-identical and a refresh
      // would be a wasted round trip on every dismissal.
      useProjectEditorHook.setState({ projectId: "7" });
      useAgentHook.setState({ task: task({ status: "awaiting_review" }), files: [file()] });

      respondWithApi(200, { success: true, data: { files: [] } });

      await useAgentHook.getState().reject("7");

      expect(requestedUrls().some((url) => url === "/api/projects/7")).toBe(false);
    });

    it("sends only the named path for a per-file accept", async () => {
      useAgentHook.setState({ task: task({ status: "awaiting_review" }) });
      respondInOrderWithApi([
        { status: 200, success: true, data: [] },
        { status: 200, success: true, data: task({ status: "awaiting_review" }) },
        { status: 200, success: true, data: { files: [] } },
      ]);

      await useAgentHook.getState().accept("7", ["chapters/intro.tex"]);

      expect(axiosRequest.mock.calls[0][0]?.data).toEqual({
        paths: ["chapters/intro.tex"],
      });
    });

    it("surfaces a refused accept and leaves the diff alone", async () => {
      useAgentHook.setState({
        task: task({ status: "awaiting_review" }),
        files: [file({ conflicted: true })],
      });
      respondWithApi(409, {
        success: false,
        message: "chapters/intro.tex changed since the agent read it.",
        data: null,
      });

      await useAgentHook.getState().accept("7");

      const state = useAgentHook.getState();
      expect(state.message).toContain("changed since");
      expect(state.files[0].conflicted).toBe(true);
      expect(state.busy).toBe(false);
    });

    it("restores the files on undo", async () => {
      useAgentHook.setState({ task: task({ status: "completed", undo_available: true }) });
      respondInOrderWithApi([
        { status: 200, success: true, data: [{ path: "chapters/intro.tex", status: "applied" }] },
        { status: 200, success: true, data: task({ status: "completed", undo_available: false }) },
        { status: 200, success: true, data: { files: [] } },
      ]);

      await useAgentHook.getState().undo("7");

      expect(requestedUrls()[0]).toBe("/api/projects/7/agent/tasks/11/undo");
      // Undo is offered once: the snapshot it restores from is now the content.
      expect(useAgentHook.getState().task?.undo_available).toBe(false);
    });
  });

  describe("loadLatest", () => {
    it("picks up a run sitting in review so a reload does not hide the diff", async () => {
      respondInOrderWithApi([
        {
          status: 200,
          success: true,
          data: [task({ status: "awaiting_review", review_expires_at: "2026-12-04T17:38:16Z" })],
        },
        { status: 200, success: true, data: { steps: [step()], total: 1 } },
        { status: 200, success: true, data: { files: [file({ drifted: true })] } },
      ]);

      await useAgentHook.getState().loadLatest("7");

      const state = useAgentHook.getState();
      expect(state.task?.status).toBe("awaiting_review");
      expect(state.task?.review_expires_at).toBe("2026-12-04T17:38:16Z");
      // Drift is carried through as data, not filtered out: the panel shows it
      // as a warning and still lets the file be accepted.
      expect(state.files[0].drifted).toBe(true);
    });

    it("holds a step once when two loads overlap", async () => {
      // Strict mode mounts the panel's effect twice in dev, and a poll that
      // overruns its interval does the same in production: both read `offset`
      // before either appends, so both page from 0 and both append the same
      // rows. Deduplicating by seq is what keeps the transcript from doubling.
      respondInOrderWithApi([
        // Both loads run in lockstep, so both list calls land before either
        // step call -- which is the whole point: both page from offset 0.
        { status: 200, success: true, data: [task({ status: "awaiting_review" })] },
        { status: 200, success: true, data: [task({ status: "awaiting_review" })] },
        { status: 200, success: true, data: { steps: [step()], total: 1 } },
        { status: 200, success: true, data: { steps: [step()], total: 1 } },
        { status: 200, success: true, data: { files: [] } },
        { status: 200, success: true, data: { files: [] } },
      ]);

      await Promise.all([
        useAgentHook.getState().loadLatest("7"),
        useAgentHook.getState().loadLatest("7"),
      ]);

      expect(useAgentHook.getState().steps[11]).toHaveLength(1);
    });

    it("resumes polling a run that is still going", async () => {
      respondInOrderWithApi([
        { status: 200, success: true, data: [task({ status: "running" })] },
        { status: 200, success: true, data: { steps: [step()], total: 1 } },
        { status: 200, success: true, data: task({ status: "completed" }) },
        noSteps(),
      ]);

      await useAgentHook.getState().loadLatest("7");

      expect(useAgentHook.getState().task?.status).toBe("completed");
    });

    it("does not put back a run the picker has moved off", async () => {
      useAgentHook.setState({ task: task({ id: 11, status: "running" }) });
      // The switch lands after the poll went out but before it came back,
      // which is the window the guard before the request cannot see.
      axiosRequest.mockImplementationOnce(async () => {
        useAgentHook.setState({
          task: task({ id: 9, status: "completed" }),
          steps: {},
          details: {},
        });
        return {
          status: 200,
          data: { success: true, message: "ok", data: task({ id: 11, status: "running" }) },
        };
      });

      await useAgentHook.getState().resume("7", 11);

      // Writing the polled run back here would swap the transcript under the
      // user and orphan every payload fetch the new run has in flight.
      expect(useAgentHook.getState().task?.id).toBe(9);
      expect(useAgentHook.getState().steps).toEqual({});
    });

    it("does nothing when the project has never run the agent", async () => {
      respondWithApi(200, { success: true, data: [] });

      await useAgentHook.getState().loadLatest("7");

      expect(useAgentHook.getState().task).toBeNull();
    });

    it("keeps the whole list but opens nothing once every run is settled", async () => {
      respondWithApi(200, {
        success: true,
        data: [task({ id: 12, status: "completed" }), task({ id: 11, status: "rejected" })],
      });

      await useAgentHook.getState().loadLatest("7");

      // Held, because every thread's messages are read back out of this list.
      expect(useAgentHook.getState().tasks.map((row) => row.id)).toEqual([12, 11]);
      // But arriving at a project is a fresh composer: the last thing you
      // asked for is rarely the next thing you want to look at, and recents is
      // how you go back to it.
      expect(useAgentHook.getState().task).toBeNull();
      expect(requestedUrls().some((url) => url.includes("/steps"))).toBe(false);
    });

    it("leaves a run started in this tab alone", async () => {
      useAgentHook.setState({ task: task({ id: 99, status: "running" }) });

      await useAgentHook.getState().loadLatest("7");

      expect(useAgentHook.getState().task?.id).toBe(99);
      expect(axiosRequest).not.toHaveBeenCalled();
    });
  });

  describe("step detail", () => {
    const detail = DETAIL;

    beforeEach(() => {
      useAgentHook.setState({
        task: task({ status: "completed" }),
        steps: { 11: [step({ seq: 5 })] },
      });
    });

    it("fetches a step's payload when its row is expanded", async () => {
      respondWithApi(200, { success: true, data: detail });

      await useAgentHook.getState().loadStepDetail("7", 11, 5);

      expect(requestedUrls()).toEqual(["/api/projects/7/agent/tasks/11/steps/5"]);
      expect(useAgentHook.getState().details["11:5"]).toEqual({ state: "ready", detail });
    });

    it("serves a re-expanded row from the cache", async () => {
      respondWithApi(200, { success: true, data: detail });
      await useAgentHook.getState().loadStepDetail("7", 11, 5);

      await useAgentHook.getState().loadStepDetail("7", 11, 5);

      // Payloads hold truncated file bodies; asking twice for one that cannot
      // change is pure waste.
      expect(axiosRequest.mock.calls.length).toBe(1);
    });

    it("tells a pruned payload apart from a step that never had one", async () => {
      const pruned = { tool_input: null, tool_output: null, message: null, payload_pruned: true };
      respondWithApi(200, { success: true, data: pruned });

      await useAgentHook.getState().loadStepDetail("7", 11, 5);

      // Without the flag the panel would render an empty box for both.
      expect(useAgentHook.getState().details["11:5"]).toEqual({
        state: "ready",
        detail: pruned,
      });
    });

    it("does not claim retention dropped a payload when the fetch failed", async () => {
      respondWithApi(502, { success: false, message: "Unable to reach the service." });

      await useAgentHook.getState().loadStepDetail("7", 11, 5);

      // A failed fetch is neither a pruned payload nor a step that never had
      // one: it says what went wrong, and stays retryable.
      expect(useAgentHook.getState().details["11:5"]).toEqual({
        state: "failed",
        message: "Unable to reach the service.",
      });
    });

    it("refetches a row whose payload failed", async () => {
      respondWithApi(502, { success: false, message: "Unable to reach the service." });
      await useAgentHook.getState().loadStepDetail("7", 11, 5);

      respondWithApi(200, { success: true, data: detail });
      await useAgentHook.getState().loadStepDetail("7", 11, 5);

      // The cache must not cache a failure, or one blip leaves the row dead
      // for the life of the panel.
      expect(useAgentHook.getState().details["11:5"]).toEqual({ state: "ready", detail });
    });

    it("does not re-request a payload already in flight", async () => {
      respondWithApi(200, { success: true, data: detail });

      await Promise.all([
        useAgentHook.getState().loadStepDetail("7", 11, 5),
        useAgentHook.getState().loadStepDetail("7", 11, 5),
      ]);

      expect(axiosRequest.mock.calls.length).toBe(1);
    });

    /**
     * The one real blocker behind the collapsed-message design: `seq` restarts
     * at 1 in every run, so a cache keyed by seq alone attaches one message's
     * payloads to another's rows. Keying by message is what lets a whole
     * thread stay open.
     */
    it("keeps two messages' payloads for the same seq apart", async () => {
      const other = { ...detail, message: "A different step." };
      respondInOrderWithApi([
        { status: 200, success: true, data: detail },
        { status: 200, success: true, data: other },
      ]);

      await useAgentHook.getState().loadStepDetail("7", 11, 5);
      await useAgentHook.getState().loadStepDetail("7", 12, 5);

      const held = useAgentHook.getState().details;
      expect(held["11:5"]).toEqual({ state: "ready", detail });
      expect(held["12:5"]).toEqual({ state: "ready", detail: other });
      // Each asked its own message's route, not the open task's.
      expect(requestedUrls()).toEqual([
        "/api/projects/7/agent/tasks/11/steps/5",
        "/api/projects/7/agent/tasks/12/steps/5",
      ]);
    });
  });

  describe("conversations", () => {
    it("starts a thread on the first message and names it after the prompt", async () => {
      respondInOrderWithApi([
        { status: 201, success: true, data: conversation({ id: 42 }) },
        { status: 201, success: true, data: task({ conversation_id: 42 }) },
        { status: 200, success: true, data: task({ status: "completed" }) },
        noSteps(),
      ]);

      useAgentHook.getState().setPrompt("Tighten chapter 2.");
      await useAgentHook.getState().submit("7");

      expect(requestedUrls()[0]).toBe("/api/projects/7/agent/conversations");
      // Named from the first message, because it is the only thing there is to
      // name a thread after -- the composer opens before the prompt exists.
      expect(axiosRequest.mock.calls[0]?.[0]?.data).toEqual({ title: "Tighten chapter 2." });
      expect(useAgentHook.getState().conversationId).toBe(42);
      // And straight into recents, which the server orders by last use.
      expect(useAgentHook.getState().conversations.map((row) => row.id)).toEqual([42]);
    });

    it("cuts an over-long first prompt down to the title column", async () => {
      respondInOrderWithApi([
        { status: 201, success: true, data: conversation() },
        { status: 201, success: true, data: task() },
        { status: 200, success: true, data: task({ status: "completed" }) },
        noSteps(),
      ]);

      useAgentHook.getState().setPrompt("x".repeat(500));
      await useAgentHook.getState().submit("7");

      // Over the column's width the server answers 422, which would read as
      // "could not start a new chat" for a prompt that is merely long.
      const body = axiosRequest.mock.calls[0]?.[0]?.data as { title: string };
      expect(body.title).toHaveLength(200);
    });

    it("continues the open thread rather than starting another", async () => {
      useAgentHook.setState({ conversationId: 42 });
      respondInOrderWithApi([
        { status: 201, success: true, data: task({ conversation_id: 42 }) },
        { status: 200, success: true, data: task({ status: "completed" }) },
        noSteps(),
      ]);

      useAgentHook.getState().setPrompt("Now shorten the abstract.");
      await useAgentHook.getState().submit("7");

      // One conversation per project, continuing indefinitely: the second
      // message is `conversation_id` on submit, never a thread of its own.
      expect(requestedUrls().some((url) => url.endsWith("/conversations"))).toBe(false);
      expect(axiosRequest.mock.calls[0]?.[0]?.data).toEqual({
        prompt: "Now shorten the abstract.",
        mode: "review",
        model: "claude-opus-5",
        conversation_id: 42,
      });
    });

    it("says so when the thread could not be started, and sends no message", async () => {
      respondWithApi(500, { success: false, message: "Could not reach the service.", data: null });

      useAgentHook.getState().setPrompt("Tighten chapter 2.");
      await useAgentHook.getState().submit("7");

      const state = useAgentHook.getState();
      expect(state.message).toContain("Could not reach the service.");
      expect(state.task).toBeNull();
      expect(state.busy).toBe(false);
      // No thread, no message: a run with nowhere to go would be a one-off
      // the panel then shows inside a conversation it is not part of.
      expect(axiosRequest.mock.calls.length).toBe(1);
    });

    it("lists this project's threads for recents", async () => {
      respondWithApi(200, {
        success: true,
        data: [conversation({ id: 42 }), conversation({ id: 7, title: null })],
      });

      await useAgentHook.getState().loadConversations("7");

      expect(requestedUrls()[0]).toBe("/api/projects/7/agent/conversations");
      // Left in the server's order, which is by last use -- the thread you
      // want to carry on from is the one you last sent to.
      expect(useAgentHook.getState().conversations.map((row) => row.id)).toEqual([42, 7]);
    });

    it("reopens a thread with every message's transcript", async () => {
      useAgentHook.setState({
        tasks: [
          task({ id: 14, conversation_id: 9, status: "completed" }),
          task({ id: 13, conversation_id: 42, status: "completed" }),
          task({ id: 12, conversation_id: 42, status: "completed" }),
        ],
      });
      respondInOrderWithApi([
        { status: 200, success: true, data: { steps: [step()], total: 1 } },
        { status: 200, success: true, data: { steps: [step({ seq: 1 })], total: 1 } },
      ]);

      await useAgentHook.getState().openConversation("7", 42);

      const state = useAgentHook.getState();
      expect(state.conversationId).toBe(42);
      expect(state.task?.id).toBe(13);
      // Both of this thread's messages, newest first so the exchange the user
      // is waiting on paints before the history behind it -- and nothing for
      // the message in the other thread.
      expect(requestedUrls()).toEqual([
        "/api/projects/7/agent/tasks/13/steps?limit=200&offset=0",
        "/api/projects/7/agent/tasks/12/steps?limit=200&offset=0",
      ]);
      expect(Object.keys(state.steps).sort()).toEqual(["12", "13"]);
    });

    it("asks nothing again for a transcript it already holds", async () => {
      useAgentHook.setState({
        tasks: [
          task({ id: 13, conversation_id: 42, status: "completed" }),
          task({ id: 12, conversation_id: 42, status: "completed" }),
        ],
        steps: { 12: [step()] },
      });
      respondInOrderWithApi([{ status: 200, success: true, data: { steps: [step()], total: 1 } }]);

      await useAgentHook.getState().openConversation("7", 42);

      // A settled message's transcript can never grow, so reopening the thread
      // costs one request for the message that was missing and none for the
      // rest. Which is what makes New chat keeping the cache worth doing.
      expect(requestedUrls()).toEqual(["/api/projects/7/agent/tasks/13/steps?limit=200&offset=0"]);
    });

    it("opens a thread whose runs are all gone as a composer pointed at it", async () => {
      useAgentHook.setState({ tasks: [task({ id: 14, conversation_id: 9 })] });

      await useAgentHook.getState().openConversation("7", 42);

      expect(useAgentHook.getState().conversationId).toBe(42);
      expect(useAgentHook.getState().task).toBeNull();
      expect(axiosRequest).not.toHaveBeenCalled();
    });

    it("puts the composer back in the thread of the message it picks up", async () => {
      useAgentHook.setState({ conversationId: 42 });
      respondInOrderWithApi([
        { status: 200, success: true, data: [task({ id: 11, conversation_id: null, status: "awaiting_review" })] },
        noSteps(),
        { status: 200, success: true, data: { files: [] } },
      ]);

      await useAgentHook.getState().loadLatest("7");

      // A one-off run belongs to no thread, so opening it has to leave the
      // composer threadless rather than quietly aiming the next message at a
      // conversation that run was never part of.
      expect(useAgentHook.getState().conversationId).toBeNull();
    });

    it("clears the run and the thread for a new chat without asking the server", () => {
      useAgentHook.setState({
        conversationId: 42,
        task: task({ status: "completed" }),
        steps: { 11: [step()] },
        details: { "11:1": { state: "ready", detail: DETAIL } },
        files: [file()],
        prompt: "half a thought",
        conversations: [conversation({ id: 42 })],
      });

      useAgentHook.getState().newChat();

      const state = useAgentHook.getState();
      expect(state.conversationId).toBeNull();
      expect(state.task).toBeNull();
      expect(state.files).toEqual([]);
      expect(state.prompt).toBe("");
      // The transcripts are a cache keyed by message, and nothing renders them
      // with no thread open -- so they stay, and going back to this thread
      // from recents costs no request.
      expect(state.steps[11]).toHaveLength(1);
      expect(state.details["11:1"]).toEqual({ state: "ready", detail: DETAIL });
      // Recents survives: it is how you get back to what you just left.
      expect(state.conversations).toHaveLength(1);
      expect(axiosRequest).not.toHaveBeenCalled();
    });

    it("knows which statuses still hold the project's one slot", () => {
      // What New chat and the recents list are disabled by: moving off an
      // unsettled run hides a diff the user still has to decide on.
      expect(holdsActiveSlot("queued")).toBe(true);
      expect(holdsActiveSlot("running")).toBe(true);
      expect(holdsActiveSlot("awaiting_review")).toBe(true);
      expect(holdsActiveSlot("completed")).toBe(false);
      expect(holdsActiveSlot("rejected")).toBe(false);
    });
  });

  describe("haltNotice", () => {
    it("says a limit in words, not as a machine prefix", () => {
      // `halt_reason` is "max_iterations: stopped after 25 iterations without
      // finishing." The prefix is for branching; printing it raw leaks an
      // internal token into a sentence a person reads.
      const halt = haltNotice(
        "max_iterations: stopped after 25 iterations without finishing."
      );
      expect(halt?.label).toBe("Iteration limit reached");
      expect(halt?.detail).toBe("stopped after 25 iterations without finishing.");
      expect(halt?.tone).toBe("error");
      // The figure survives: the label says what happened, the detail says how far.
      expect(halt?.detail).toContain("25");
    });

    it("does not colour a run the user stopped themselves", () => {
      // Cancelling is the one halt they chose. Red here would be the panel
      // telling someone off for pressing their own button.
      expect(haltNotice("cancelled: this run was cancelled.")?.tone).toBe("muted");
      expect(haltNotice("max_compiles: stopped after 20 compiles.")?.tone).toBe("error");
    });

    it("still speaks up for a halt it has no label for", () => {
      // An unknown prefix must not render as a clean ending. The whole string
      // is the honest fallback.
      const halt = haltNotice("something_new: the floor gave way.");
      expect(halt?.tone).toBe("error");
      expect(halt?.detail).toBe("something_new: the floor gave way.");
    });

    it("is nothing at all for a run that ended cleanly", () => {
      expect(haltNotice(null)).toBeNull();
    });
  });

  describe("formatting", () => {
    it("shows a step duration at a readable scale", () => {
      expect(formatDuration(740)).toBe("740ms");
      expect(formatDuration(2140)).toBe("2.1s");
      expect(formatDuration(null)).toBe("");
    });
  });

  /**
   * The live line at the foot of the thread. Pure, so it is tested here rather
   * than through the panel: every input is something the poll already carries.
   */
  describe("activity line", () => {
    const started = Date.parse("2026-12-02T10:00:00Z");

    it("says nothing at all once the run is no longer in flight", () => {
      // The one hard rule: a "Thinking..." stuck on a finished run is worse
      // than no indicator.
      for (const status of ["completed", "awaiting_review", "failed", "cancelled"] as const) {
        expect(activityLine(task({ status }), [step()], started)).toBeNull();
      }
      expect(activityLine(null, [], started)).toBeNull();
    });

    it("waits on the queue before anything has happened", () => {
      expect(activityLine(task({ status: "queued" }), [], started + 2_000)).toBe(
        "Waiting to start..."
      );
    });

    it("stops blaming the queue when no worker is draining it", () => {
      // The failure mode this exists for: the worker was not running, the task
      // sat queued for ever, and the panel said nothing.
      expect(activityLine(task({ status: "queued" }), [], started + 11_000)).toBe(
        "Still waiting for a worker to pick this up."
      );
    });

    it("follows the latest step", () => {
      const thinking = [step({ seq: 1, node: "plan" })];
      expect(activityLine(task({ status: "running" }), thinking, started)).toBe("Thinking...");

      const reading = [
        ...thinking,
        step({ seq: 2, node: "tool", tool_name: "read_file", summary: "main.tex" }),
      ];
      expect(activityLine(task({ status: "running" }), reading, started)).toBe(
        "Reading main.tex..."
      );

      const editing = [
        ...reading,
        step({
          seq: 3,
          node: "tool",
          tool_name: "edit_file",
          summary: "chapters/intro.tex · 1 replacement",
        }),
      ];
      // The path, not the server's whole summary: "1 replacement" is a result,
      // and this line is about what is happening.
      expect(activityLine(task({ status: "running" }), editing, started)).toBe(
        "Editing chapters/intro.tex..."
      );

      const compiling = [
        ...editing,
        step({ seq: 4, node: "tool", tool_name: "compile", summary: "ok · 0 errors" }),
      ];
      expect(activityLine(task({ status: "running" }), compiling, started)).toBe("Compiling...");

      const finishing = [...compiling, step({ seq: 5, node: "finalise" })];
      expect(activityLine(task({ status: "running" }), finishing, started)).toBe(
        "Finishing up..."
      );
    });

    it("names a tool it has no wording for rather than going blank", () => {
      const steps = [step({ seq: 1, node: "tool", tool_name: "sort_bibliography" })];
      expect(activityLine(task({ status: "running" }), steps, started)).toBe(
        "Running sort_bibliography..."
      );
    });
  });
});
