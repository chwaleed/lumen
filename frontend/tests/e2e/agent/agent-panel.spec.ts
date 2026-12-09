import type { Page } from "@playwright/test";
import { signInAsNewUser } from "../support/auth";
import { expect, test } from "../support/test-base";

/**
 * E11 -- the panel drives a run end to end.
 *
 * Two layers, because they fail for different reasons:
 *
 * - The stubbed tests still need the API (the project route is a Server
 *   Component, so `page.route` cannot fake the project itself) but fake the
 *   agent endpoints in the browser. They drive the whole flow deterministically
 *   without a model: step list, totals, cancel, per-file accept, undo.
 * - "reaches the real agent routes" stubs nothing. It is this phase's seam, and
 *   the only thing that proves the panel and the router agree on the contract.
 *   It deliberately stops at "the run was accepted and is on the queue": a run
 *   that finishes needs a real model call, which no test makes.
 */

const TASK_ID = 11;

/** The mutable world the stub serves. Tests advance it between polls. */
type AgentWorld = {
  task: Record<string, unknown> | null;
  /** The messages before the open one, newest first -- the rest of the thread. */
  past?: Record<string, unknown>[];
  /** This project's threads, most recently used first. */
  conversations?: Record<string, unknown>[];
  steps: Record<string, unknown>[];
  /**
   * Per-message transcripts, for a thread with more than one message in it.
   * Falls back to `steps` for the tests that only ever have one.
   */
  stepsByTask?: Record<number, Record<string, unknown>[]>;
  files: Record<string, unknown>[];
};

const CONVERSATION_ID = 3;

function envelope(data: unknown, message = "ok") {
  return JSON.stringify({ success: true, message, data });
}

function task(overrides: Record<string, unknown> = {}) {
  return {
    id: TASK_ID,
    status: "queued",
    mode: "review",
    model: "claude-opus-5",
    prompt: "Tighten the introduction.",
    conversation_id: CONVERSATION_ID,
    iterations_used: 0,
    max_iterations: 25,
    compiles_used: 0,
    max_compiles: 20,
    tokens_used: 0,
    max_tokens: 2_000_000,
    cost_microdollars: 0,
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

function step(overrides: Record<string, unknown> = {}) {
  return {
    seq: 1,
    node: "plan",
    iteration: 1,
    tool_name: null,
    summary: null,
    message: "Reading chapters/intro.tex first.",
    error: null,
    duration_ms: 2140,
    cost_microdollars: 4200,
    created_at: "2026-12-02T10:00:01Z",
    ...overrides,
  };
}

function conversation(overrides: Record<string, unknown> = {}) {
  return {
    id: CONVERSATION_ID,
    title: "Tighten the introduction.",
    created_at: "2026-12-02T10:00:00Z",
    updated_at: "2026-12-02T10:05:00Z",
    ...overrides,
  };
}

function file(overrides: Record<string, unknown> = {}) {
  return {
    path: "chapters/intro.tex",
    op: "edit",
    status: "pending",
    preview_content: "\\section{Introduction}\nA tighter opening.",
    conflicted: false,
    drifted: false,
    ...overrides,
  };
}

/**
 * Fakes the agent endpoints the store talks to.
 *
 * One handler for all of them rather than eight `page.route` calls: Playwright
 * resolves overlapping patterns by registration order, and a single dispatch
 * keeps that from mattering.
 */
async function stubAgent(page: Page, world: AgentWorld) {
  const submitted: Record<string, unknown>[] = [];
  let nextTaskId = TASK_ID;

  await page.route("**/api/projects/*/agent/**", async (route) => {
    const url = new URL(route.request().url());
    const method = route.request().method();
    const json = (data: unknown) =>
      route.fulfill({ status: 200, contentType: "application/json", body: envelope(data) });

    // The recents list, and the thread a fresh composer starts on its first
    // message. Checked before the task routes only for readability: the two
    // paths do not overlap.
    if (url.pathname.endsWith("/agent/conversations")) {
      if (method === "POST") {
        const body = route.request().postDataJSON() as { title?: string };
        const started = conversation({ title: body.title ?? null });
        world.conversations = [started, ...(world.conversations ?? [])];
        return json(started);
      }
      return json(world.conversations ?? []);
    }

    if (url.pathname.endsWith("/agent/tasks")) {
      if (method === "POST") {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        submitted.push(body);
        // A follow-up is a new row, and the message it follows becomes part of
        // the thread's history -- which is what the list route would then
        // return it as.
        if (world.task) {
          world.past = [world.task, ...(world.past ?? [])];
        }
        world.task = task({
          id: nextTaskId,
          status: "queued",
          prompt: body.prompt,
          mode: body.mode,
          model: body.model,
          conversation_id: body.conversation_id,
        });
        nextTaskId += 1;
        return json(world.task);
      }
      // Newest first, the open message ahead of the rest of its thread.
      return json([...(world.task ? [world.task] : []), ...(world.past ?? [])]);
    }

    // The poll endpoint, and what every accept/reject/undo re-reads afterwards.
    if (/\/agent\/tasks\/\d+$/.test(url.pathname)) {
      return json(world.task);
    }

    if (url.pathname.endsWith("/steps")) {
      const asked = Number(url.pathname.match(/tasks\/(\d+)\/steps$/)?.[1]);
      const all = world.stepsByTask?.[asked] ?? world.steps;
      const offset = Number(url.searchParams.get("offset") ?? 0);
      return json({ steps: all.slice(offset), total: all.length });
    }

    // One step's payload, fetched only when its tool row is expanded.
    if (/\/steps\/\d+$/.test(url.pathname)) {
      return json({
        tool_input: { path: "chapters/intro.tex", replace_all: false },
        tool_output: { path: "chapters/intro.tex", replaced: 1 },
        message: "Renamed the section.",
        payload_pruned: false,
      });
    }

    if (url.pathname.endsWith("/diff")) {
      return json({ files: world.files });
    }

    if (url.pathname.endsWith("/cancel")) {
      world.task = { ...world.task, status: "cancelled" };
      return json(world.task);
    }

    if (url.pathname.endsWith("/accept") || url.pathname.endsWith("/reject")) {
      const accepted = url.pathname.endsWith("/accept");
      const body = route.request().postDataJSON() as { paths?: string[] };
      const paths = body?.paths;

      world.files = world.files.map((entry) =>
        !paths || paths.includes(entry.path as string)
          ? { ...entry, status: accepted ? "applied" : "rejected" }
          : entry
      );
      const settled = world.files.every((entry) => entry.status !== "pending");
      world.task = {
        ...world.task,
        // Undo exists as soon as something has been written, and review stays
        // open while any file is still pending.
        undo_available: accepted,
        status: settled ? (accepted ? "completed" : "rejected") : "awaiting_review",
      };
      return json(world.files);
    }

    if (url.pathname.endsWith("/undo")) {
      world.files = world.files.map((entry) => ({ ...entry, status: "pending" }));
      world.task = { ...world.task, undo_available: false, status: "awaiting_review" };
      return json(world.files);
    }

    return json(null);
  });

  return submitted;
}

async function newProject(page: Page, name: string) {
  const created = await page.request.post("/api/projects", {
    data: { name, template_id: "academic" },
  });
  expect(created.ok()).toBe(true);
  return (await created.json()).data.id as number;
}

/**
 * Opens the editor and waits for it to be interactive.
 *
 * Playwright considers a server-rendered button clickable the moment it is
 * painted, which is before React has attached its handler. Monaco only ever
 * mounts on the client, so its presence stands in for "hydrated".
 *
 * The panel is the left sidebar's agent tab, so the activity bar's Sparkles
 * button is what reveals it.
 */
async function openPanel(page: Page, projectId: number) {
  await page.goto(`/project/${projectId}`);
  await expect(page.locator(".monaco-editor").first()).toBeVisible({ timeout: 30_000 });
  await page.getByRole("button", { name: "Agent", exact: true }).click();
  return page.getByRole("complementary", { name: "Agent" });
}

test.describe("agent panel @backend", () => {
  let projectId: number;

  test.beforeEach(async ({ page }) => {
    await signInAsNewUser(page, "agent");
    projectId = await newProject(page, "Agent Project");
  });

  test("drives a run from prompt to accepted diff", async ({ page, proof }) => {
    const world: AgentWorld = { task: null, steps: [], files: [] };
    await stubAgent(page, world);

    const panel = await openPanel(page, projectId);
    await expect(panel.getByLabel("Agent prompt")).toBeVisible();
    // The two inline pickers show the defaults as plain text. "Manual" is the
    // label; `review` is still the value on the wire. An agent that silently
    // rewrites a thesis is not a good first impression.
    await expect(panel.getByLabel("Agent model")).toHaveText(/Opus 5/);
    await expect(panel.getByLabel("Agent edit mode")).toHaveText(/Manual/);
    await proof("empty agent panel with model and mode pickers");

    await panel.getByLabel("Agent prompt").fill("Tighten the introduction.");

    // The first poll finds a running task with one step on it.
    world.steps = [step()];
    const submit = page.waitForResponse(
      (response) =>
        response.url().endsWith("/agent/tasks") && response.request().method() === "POST"
    );
    await panel.getByRole("button", { name: "Start agent" }).click();
    // Wait for the POST to land before advancing the world: the handler writes
    // the queued task, and mutating first would be overwritten by it.
    await submit;
    world.task = task({ status: "running", iterations_used: 1, cost_microdollars: 4200 });

    await expect(panel.getByText("Running")).toBeVisible();
    await expect(panel.getByText("Reading chapters/intro.tex first.")).toBeVisible();
    await expect(panel.getByLabel("Run totals")).toContainText("1/25");
    await proof("live transcript while the run goes");

    // The transcript grows and the totals move as the run progresses. A tool
    // call joins its turn's collapsed group rather than becoming a row of its
    // own, so the prompt plus one turn is still two items.
    world.steps = [
      ...world.steps,
      step({
        seq: 2,
        node: "tool",
        tool_name: "edit_file",
        summary: "chapters/intro.tex · 1 replacement",
        message: null,
        duration_ms: 940,
      }),
    ];
    world.task = task({ status: "running", iterations_used: 2, compiles_used: 1, cost_microdollars: 12500 });

    const group = panel.locator("[data-agent-tool-group]");
    await expect(group).toContainText("1 tool call");
    await expect(panel.getByLabel("Agent transcript").locator("> li")).toHaveCount(2);

    // Expanding the group, then the call, fetches that step's payload.
    await group.getByText("1 tool call").click();
    await panel.locator("[data-agent-step='2']").getByText("edit_file").click();
    await expect(panel.locator("[data-agent-step='2']")).toContainText("chapters/intro.tex");

    await expect(panel.getByLabel("Run totals")).toContainText("2/25");
    await expect(panel.getByLabel("Run totals")).toContainText("1/20");
    // No cost: the panel never prices a run back to the user, so the totals
    // carry the two ceilings and nothing resembling a dollar figure.
    await expect(panel.getByLabel("Run totals")).not.toContainText("$");

    // Review: one clean file, one drifted, one conflicted.
    world.files = [
      file(),
      file({ path: "chapters/method.tex", drifted: true }),
      file({ path: "chapters/results.tex", conflicted: true }),
    ];
    world.task = task({
      status: "awaiting_review",
      iterations_used: 3,
      compiles_used: 1,
      cost_microdollars: 18811,
      review_expires_at: "2026-12-04T17:38:16Z",
      summary: "Rewrote the introduction and tightened the method.",
    });

    const review = panel.getByRole("region", { name: "Agent review" });
    await expect(review).toBeVisible();
    await expect(panel.getByText("Awaiting review")).toBeVisible();

    // Accept-all is still the default action. Every changed file is listed, but
    // only one is open at a time: the first still awaiting approval.
    await expect(review.getByRole("button", { name: "Accept all" })).toBeVisible();
    const rows = review.locator("[data-agent-file]");
    await expect(rows).toHaveCount(3);
    await expect(review).toContainText("3 files left to review");

    const open = review.locator("[data-agent-file-focused]");
    await expect(open).toHaveAttribute("data-agent-file", "chapters/intro.tex");
    await expect(open.getByRole("button", { name: "Accept" })).toBeEnabled();
    await expect(open.getByRole("button", { name: "Reject" })).toBeEnabled();

    // The queue carries exactly one set of file actions, so there is nothing to
    // hunt through and nothing to mis-click.
    await expect(review.getByRole("button", { name: "Accept", exact: true })).toHaveCount(1);
    // A conflict is badged even while collapsed: it is the one flag that
    // changes what the user can do with the file.
    await expect(rows.nth(2)).toContainText("conflict");

    // The expiry is surfaced so the sweeper's auto-reject is not a surprise.
    await expect(review).toContainText("rejected automatically after");
    await proof("first file open, the rest queued");

    // Accepting hands the review straight to the next pending file rather than
    // re-rendering the same list.
    await open.getByRole("button", { name: "Accept" }).click();
    await expect(rows.nth(0)).toContainText("applied");
    await expect(open).toHaveAttribute("data-agent-file", "chapters/method.tex");
    await expect(review).toContainText("2 files left to review");

    // Drift is a warning, not a blocker: now that this file is the open one it
    // says so, and its Accept still works.
    await expect(open).toContainText("a file the agent read has changed");
    await expect(open.getByRole("button", { name: "Accept" })).toBeEnabled();

    // After accept, undo is offered while it is still valid.
    const undo = review.getByRole("button", { name: "Undo these changes" });
    await expect(undo).toBeVisible();
    await proof("one file accepted, review moved on");

    await undo.click();
    await expect(review.getByRole("button", { name: "Undo these changes" })).toHaveCount(0);
    // Everything is pending again, and the user keeps their place in the queue.
    await expect(rows.nth(0)).not.toContainText("applied");
    await expect(review).toContainText("3 files left to review");
    await proof("undone, back to pending");
  });

  /**
   * The flow the per-file queue exists for: three files, three decisions, no
   * hunting in between, and a closed-out review at the end rather than a list
   * with nothing left to do in it.
   */
  test("walks the pending files one decision at a time", async ({ page, proof }) => {
    const world: AgentWorld = {
      task: task({
        status: "awaiting_review",
        iterations_used: 3,
        summary: "Rewrote the introduction.",
      }),
      steps: [step()],
      files: [
        file(),
        file({ path: "chapters/method.tex" }),
        file({ path: "chapters/results.tex", conflicted: true }),
      ],
    };
    await stubAgent(page, world);

    const panel = await openPanel(page, projectId);
    const review = panel.getByRole("region", { name: "Agent review" });
    const open = review.locator("[data-agent-file-focused]");

    await expect(open).toHaveAttribute("data-agent-file", "chapters/intro.tex");
    await open.getByRole("button", { name: "Accept" }).click();

    await expect(open).toHaveAttribute("data-agent-file", "chapters/method.tex");
    await open.getByRole("button", { name: "Accept" }).click();

    // The conflicted file is last in the queue and cannot be accepted, so the
    // only way to finish the review is to reject it. Skip is gone with nothing
    // left to skip to.
    await expect(open).toHaveAttribute("data-agent-file", "chapters/results.tex");
    await expect(open.getByRole("button", { name: "Accept" })).toBeDisabled();
    await expect(open).toContainText("Conflicted");
    await expect(review.getByRole("button", { name: "Skip" })).toHaveCount(0);
    await proof("conflicted file last in the queue");

    await open.getByRole("button", { name: "Reject" }).click();

    // Nothing pending means the review is over: the outcome, not an expanded
    // row with disabled buttons on it.
    await expect(review).toContainText("Review complete: 2 applied, 1 rejected");
    await expect(review.locator("[data-agent-file-focused]")).toHaveCount(0);
    await expect(review.getByRole("button", { name: "Accept all" })).toHaveCount(0);
    await proof("review closed out");
  });

  /**
   * A conflicted file sitting in the middle of a run must not dead-end the
   * queue: Skip moves past it without rejecting work the user may still want.
   */
  test("skips past a conflicted file without deciding it", async ({ page, proof }) => {
    const world: AgentWorld = {
      task: task({ status: "awaiting_review", iterations_used: 2 }),
      steps: [step()],
      files: [
        file({ path: "chapters/intro.tex", conflicted: true }),
        file({ path: "chapters/method.tex" }),
      ],
    };
    await stubAgent(page, world);

    const panel = await openPanel(page, projectId);
    const review = panel.getByRole("region", { name: "Agent review" });
    const open = review.locator("[data-agent-file-focused]");

    await expect(open).toHaveAttribute("data-agent-file", "chapters/intro.tex");
    await expect(open.getByRole("button", { name: "Accept" })).toBeDisabled();

    await open.getByRole("button", { name: "Skip" }).click();

    // Past it, with the conflicted file still pending rather than rejected.
    await expect(open).toHaveAttribute("data-agent-file", "chapters/method.tex");
    await expect(review.locator("[data-agent-file]").nth(0)).not.toContainText("rejected");
    await expect(review).toContainText("2 files left to review");
    await proof("skipped past the conflict");
  });

  test("accepts the whole diff in one click", async ({ page, proof }) => {
    const world: AgentWorld = {
      task: task({
        status: "awaiting_review",
        iterations_used: 3,
        review_expires_at: "2026-12-04T17:38:16Z",
      }),
      steps: [step()],
      files: [file(), file({ path: "chapters/method.tex" })],
    };
    await stubAgent(page, world);

    const panel = await openPanel(page, projectId);
    const review = panel.getByRole("region", { name: "Agent review" });

    await review.getByRole("button", { name: "Accept all" }).click();

    await expect(review.locator("[data-agent-file]").nth(0)).toContainText("applied");
    await expect(review.locator("[data-agent-file]").nth(1)).toContainText("applied");
    await expect(panel.getByText("Completed")).toBeVisible();
    await proof("whole diff accepted");
  });

  test("cancels a run that is still going", async ({ page, proof }) => {
    const world: AgentWorld = {
      task: task({ status: "running", iterations_used: 2 }),
      steps: [step()],
      files: [],
    };
    await stubAgent(page, world);

    const panel = await openPanel(page, projectId);
    await expect(panel.getByText("Running")).toBeVisible();

    await panel.getByRole("button", { name: "Cancel run" }).click();

    await expect(panel.getByText("Cancelled")).toBeVisible();
    // The prompt box comes back once nothing is in flight.
    await expect(panel.getByRole("button", { name: "Start agent" })).toBeVisible();
    await proof("cancelled run");
  });

  test("sends the chosen mode with the prompt", async ({ page }) => {
    const world: AgentWorld = { task: null, steps: [], files: [] };
    const submitted = await stubAgent(page, world);

    const panel = await openPanel(page, projectId);
    // The menu is PORTALED -- it renders outside the 260px sidebar so it
    // cannot be clipped, which is why the item is found on `page`, not `panel`.
    await panel.getByLabel("Agent edit mode").click();
    await page.getByRole("menuitemradio", { name: /Auto/ }).click();
    await expect(panel.getByLabel("Agent edit mode")).toHaveText(/Auto/);
    await panel.getByLabel("Agent prompt").fill("Fix every undefined reference.");
    await panel.getByRole("button", { name: "Start agent" }).click();

    await expect(panel.getByText("Queued")).toBeVisible();
    // The thread came first and the message names it: continuing a
    // conversation is this field, never a route of its own.
    expect(submitted[0]).toEqual({
      prompt: "Fix every undefined reference.",
      mode: "auto",
      model: "claude-opus-5",
      conversation_id: CONVERSATION_ID,
    });
  });

  test("sends the chosen model with the prompt", async ({ page, proof }) => {
    // The whole point of the picker. A model that is shown but not sent looks
    // identical in the panel, so this asserts the request body.
    const world: AgentWorld = { task: null, steps: [], files: [] };
    const submitted = await stubAgent(page, world);

    const panel = await openPanel(page, projectId);
    await panel.getByLabel("Agent model").click();
    // Portaled, so the menu is not clipped by the sidebar -- which can be
    // dragged down to 200px, narrower than the menu itself.
    await expect(page.getByRole("menuitemradio", { name: /Opus 5/ })).toBeVisible();
    await proof("model picker open");

    await page.getByRole("menuitemradio", { name: /Haiku 4\.5/ }).click();
    await expect(panel.getByLabel("Agent model")).toHaveText(/Haiku 4\.5/);

    await panel.getByLabel("Agent prompt").fill("Spell-check the abstract.");
    await panel.getByRole("button", { name: "Start agent" }).click();

    await expect(panel.getByText("Queued")).toBeVisible();
    expect(submitted[0]).toEqual({
      prompt: "Spell-check the abstract.",
      mode: "review",
      model: "claude-haiku-4-5",
      conversation_id: CONVERSATION_ID,
    });
    await proof("run started on the picked model");
  });

  /**
   * The point of threading: a second message lands in the same conversation,
   * and the whole thread reads as one transcript when it is reopened.
   */
  test("carries a thread on and reopens it from recents", async ({ page, proof }) => {
    const world: AgentWorld = {
      task: task({
        id: 12,
        status: "completed",
        prompt: "Now tighten the method.",
        summary: "Tightened the method.",
      }),
      past: [
        task({
          id: 9,
          status: "completed",
          prompt: "Tighten the introduction.",
          summary: "Rewrote the introduction.",
        }),
      ],
      conversations: [conversation()],
      steps: [step()],
      files: [],
    };
    const submitted = await stubAgent(page, world);

    const panel = await openPanel(page, projectId);

    // Arriving is a fresh composer even though this project has a thread: the
    // last thing you asked for is rarely the next thing you want to look at.
    await expect(panel.getByText("Ask the agent to change this project")).toBeVisible();
    await proof("fresh composer with recents above it");

    await panel.getByRole("button", { name: /Recent chats/ }).click();
    await page.locator("[data-agent-conversation='3']").click();

    // One continuous transcript: the earlier message and what came of it, then
    // the newest message with its steps open.
    const thread = panel.getByLabel("Agent conversation");
    await expect(thread).toContainText("Tighten the introduction.");
    await expect(thread).toContainText("Rewrote the introduction.");
    await expect(thread).toContainText("Now tighten the method.");
    await expect(thread).toContainText("Reading chapters/intro.tex first.");
    // Only the open message carries its transcript; the earlier one offers it.
    await expect(panel.locator("[data-agent-message='9']")).toBeVisible();
    await proof("thread reopened from recents");

    // Carrying on: the next message continues this thread rather than starting
    // another, which is what keeps the agent's memory of the first one.
    await panel.getByLabel("Agent prompt").fill("And the results chapter.");
    await panel.getByRole("button", { name: "Start agent" }).click();

    await expect(panel.getByText("Queued")).toBeVisible();
    expect(submitted[0]).toEqual({
      prompt: "And the results chapter.",
      mode: "review",
      model: "claude-opus-5",
      conversation_id: CONVERSATION_ID,
    });
    // One active run per project still holds, so nothing may move off it until
    // this message is settled.
    await expect(panel.getByRole("button", { name: /New chat/ })).toBeDisabled();
    await proof("second message in the same thread");
  });

  /**
   * The regression test this panel did not have.
   *
   * Two messages sent one after the other, the way a user actually works: ask,
   * read the answer, ask a follow-up. The follow-up used to wipe the live
   * transcript and collapse the first exchange to a one-line button, and every
   * test here passed while it shipped -- because each one only ever sent one
   * message.
   */
  test("keeps the first answer on screen after a follow-up", async ({ page, proof }) => {
    const world: AgentWorld = {
      task: null,
      conversations: [],
      steps: [],
      stepsByTask: {
        11: [
          step({ message: "The opening paragraph repeated the abstract." }),
          step({
            seq: 2,
            node: "tool",
            tool_name: "edit_file",
            summary: "chapters/intro.tex · 1 replacement",
            message: null,
          }),
        ],
        12: [step({ message: "The method section now leads with the design." })],
      },
      files: [],
    };
    await stubAgent(page, world);

    const panel = await openPanel(page, projectId);
    const thread = panel.getByLabel("Agent conversation");

    const first = page.waitForResponse(
      (response) =>
        response.url().endsWith("/agent/tasks") && response.request().method() === "POST"
    );
    await panel.getByLabel("Agent prompt").fill("Tighten the introduction.");
    await panel.getByRole("button", { name: "Start agent" }).click();
    await first;
    world.task = task({
      id: 11,
      status: "completed",
      prompt: "Tighten the introduction.",
      summary: "Rewrote the introduction.",
    });

    await expect(thread).toContainText("The opening paragraph repeated the abstract.");
    await expect(thread).toContainText("Rewrote the introduction.");
    await proof("first exchange answered");

    // The follow-up, in the same chat. Nobody pressed New chat, so this must
    // land under what is already there.
    const second = page.waitForResponse(
      (response) =>
        response.url().endsWith("/agent/tasks") && response.request().method() === "POST"
    );
    await panel.getByLabel("Agent prompt").fill("Now the method chapter.");
    await panel.getByRole("button", { name: "Start agent" }).click();
    await second;
    world.task = task({
      id: 12,
      status: "completed",
      prompt: "Now the method chapter.",
      summary: "Tightened the method.",
    });

    await expect(thread).toContainText("The method section now leads with the design.");

    // THE ASSERTION. The first message is still a full transcript of its own --
    // the prompt, the model's text, its summary and its collapsed tool group --
    // and not a one-line stub standing in for it.
    const earlier = panel.locator("[data-agent-message='11']");
    await expect(earlier.getByLabel("Agent transcript")).toContainText(
      "Tighten the introduction."
    );
    await expect(earlier.getByLabel("Agent transcript")).toContainText(
      "The opening paragraph repeated the abstract."
    );
    await expect(earlier).toContainText("Rewrote the introduction.");
    await expect(earlier.locator("[data-agent-tool-group]")).toContainText("1 tool call");

    // Two exchanges, two transcripts, oldest at the top. Nothing collapsed and
    // nothing removed.
    await expect(panel.getByLabel("Agent transcript")).toHaveCount(2);
    await expect(panel.locator("[data-agent-message]").first()).toHaveAttribute(
      "data-agent-message",
      "11"
    );
    await proof("both exchanges in one thread");

    // And the earlier message's tool payloads still belong to it: seq restarts
    // at 1 in every run, so this is what a cache keyed by seq alone got wrong.
    await earlier.locator("[data-agent-tool-group]").getByText("1 tool call").click();
    await earlier.locator("[data-agent-step='2']").getByText("edit_file").click();
    await expect(earlier.locator("[data-agent-step='2']")).toContainText("chapters/intro.tex");
    await proof("the first message's tool payload, still its own");
  });

  /**
   * The live line, which is the only thing between "Running" and silence while
   * a run takes minutes.
   */
  test("says what the run is doing, and stops when it is done", async ({ page, proof }) => {
    const world: AgentWorld = {
      task: task({ status: "running", iterations_used: 1 }),
      steps: [step()],
      files: [],
    };
    await stubAgent(page, world);

    const panel = await openPanel(page, projectId);
    const activity = panel.locator("[data-agent-activity]");

    // A plan step means the model has the floor.
    await expect(activity).toHaveText("Thinking...");
    await proof("thinking");

    // It follows the latest step, and names what that step touched.
    world.steps = [
      ...world.steps,
      step({
        seq: 2,
        node: "tool",
        tool_name: "read_file",
        summary: "chapters/intro.tex",
        message: null,
      }),
    ];
    await expect(activity).toHaveText("Reading chapters/intro.tex...");
    await proof("reading a file");

    world.task = task({ status: "completed", iterations_used: 2, summary: "Done." });

    // Gone, not stuck: a "Thinking..." left on a finished run is worse than no
    // indicator at all.
    await expect(activity).toHaveCount(0);
    await expect(panel.getByText("Completed")).toBeVisible();
    await proof("finished, line gone");
  });

  test("starts over on New chat without losing the thread behind it", async ({ page, proof }) => {
    const world: AgentWorld = {
      task: task({ id: 12, status: "completed", summary: "Rewrote the introduction." }),
      conversations: [conversation()],
      steps: [step()],
      files: [],
    };
    await stubAgent(page, world);

    const panel = await openPanel(page, projectId);
    await panel.getByRole("button", { name: /Recent chats/ }).click();
    await page.locator("[data-agent-conversation='3']").click();
    await expect(panel.getByLabel("Agent conversation")).toContainText(
      "Tighten the introduction."
    );

    await panel.getByRole("button", { name: /New chat/ }).click();

    // An empty composer, and no request made: the thread itself is created by
    // the first message, so a New chat nobody sends to leaves nothing behind.
    await expect(panel.getByLabel("Agent conversation")).toHaveCount(0);
    await expect(panel.getByLabel("Agent prompt")).toHaveValue("");
    await expect(panel.getByText("Ask the agent to change this project")).toBeVisible();
    // Recents still has the thread that was just left.
    await expect(panel.getByRole("button", { name: /Recent chats/ })).toBeVisible();
    await proof("new chat with the old thread still in recents");
  });

  /**
   * The seam: no stubs at all, so this is the first real call the panel makes
   * against the agent router. It asserts the contract holds end to end --
   * relative path, proxy, router, service, database -- and stops short of a
   * finished run, which would need a model call.
   */
  test("reaches the real agent routes @backend", async ({ page, proof }) => {
    const panel = await openPanel(page, projectId);

    // A project with no runs: the list route answered, and the panel believes it.
    await expect(panel.getByText("Ask the agent to change this project")).toBeVisible();

    await panel.getByLabel("Agent prompt").fill("Add a short conclusion section.");
    await panel.getByRole("button", { name: "Start agent" }).click();

    // The submit route created a row with this project's ceilings snapshotted
    // onto it, and the panel is now watching it.
    await expect(panel.getByText("Add a short conclusion section.")).toBeVisible();
    await expect(panel.getByLabel("Run totals")).toContainText("/25");
    await expect(panel.getByRole("button", { name: "Cancel run" })).toBeVisible();
    await proof("real run accepted by the backend");

    // Cancel is a real call too, and it is what leaves the project submittable
    // again for the next test run.
    await panel.getByRole("button", { name: "Cancel run" }).click();
    // Exact, because cancelling now also writes a halt reason, and "Stopped
    // early: cancelled: ..." is a substring match on the status badge's text.
    await expect(panel.getByText("Cancelled", { exact: true })).toBeVisible();
    await proof("real run cancelled");
  });
});
