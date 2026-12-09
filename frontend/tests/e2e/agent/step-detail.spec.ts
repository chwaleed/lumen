import type { Page } from "@playwright/test";
import { signInAsNewUser } from "../support/auth";
import { expect, test } from "../support/test-base";

/**
 * A row's payload belongs to its own message, and survives a bad request.
 *
 * Two messages of one thread, both rendered in full, both with a `list_files`
 * call at seq 2 -- because seq restarts at 1 in every run. A payload cache
 * keyed by seq alone would hand one message's payload to the other's row,
 * which is the single real reason the panel used to collapse every message but
 * the newest. One of the two runs is still polling throughout, since a request
 * in flight is what used to decide which run a payload was filed under.
 */

const RUNNING_ID = 21;
const PICKED_ID = 20;

function envelope(data: unknown) {
  return JSON.stringify({ success: true, message: "ok", data });
}

function task(id: number, overrides: Record<string, unknown> = {}) {
  return {
    id,
    status: "completed",
    mode: "review",
    model: "claude-opus-5",
    prompt: `run ${id}`,
    // Both runs are messages in one thread, which is what puts them in the
    // same transcript and makes switching between them a click on the earlier
    // message rather than a trip through a separate list.
    conversation_id: 3,
    iterations_used: 1,
    max_iterations: 25,
    compiles_used: 0,
    max_compiles: 20,
    tokens_used: 10,
    max_tokens: 2_000_000,
    cost_microdollars: 100,
    halt_reason: null,
    summary: null,
    review_expires_at: null,
    undo_available: false,
    created_at: "2026-12-02T10:00:00Z",
    started_at: "2026-12-02T10:00:00Z",
    finished_at: "2026-12-02T10:01:00Z",
    ...overrides,
  };
}

/** A plan step and the one tool call it made, the same seqs in every run. */
const STEPS = [
  {
    seq: 1,
    node: "plan",
    iteration: 1,
    tool_name: null,
    summary: null,
    message: "Looking around first.",
    error: null,
    duration_ms: 100,
    cost_microdollars: 1,
    created_at: "2026-12-02T10:00:01Z",
  },
  {
    seq: 2,
    node: "tool",
    iteration: 1,
    tool_name: "list_files",
    summary: "3 files",
    message: null,
    error: null,
    duration_ms: 20,
    cost_microdollars: 0,
    created_at: "2026-12-02T10:00:02Z",
  },
];

type StubOptions = {
  /** Resolves a step payload only once the newest run's poll has answered. */
  pollBeforeDetail?: boolean;
  /** How many step-payload requests to fail before answering one. */
  failDetails?: number;
};

async function stubAgent(page: Page, options: StubOptions = {}) {
  let detailAsked = () => {};
  const detailRequested = new Promise<void>((resolve) => {
    detailAsked = resolve;
  });
  let pollAnswered = () => {};
  const pollDone = new Promise<void>((resolve) => {
    pollAnswered = resolve;
  });
  let pollArrived = () => {};
  const pollSeen = new Promise<void>((resolve) => {
    pollArrived = resolve;
  });
  let failures = options.failDetails ?? 0;

  await page.route("**/api/projects/*/agent/**", async (route) => {
    const url = new URL(route.request().url());
    const json = (data: unknown) =>
      route.fulfill({ status: 200, contentType: "application/json", body: envelope(data) });

    // The newest run is still going, so the panel picks it up and polls it.
    if (url.pathname.endsWith("/agent/tasks")) {
      return json([
        task(RUNNING_ID, { status: "running", finished_at: null }),
        task(PICKED_ID),
      ]);
    }

    const detail = url.pathname.match(/\/agent\/tasks\/(\d+)\/steps\/(\d+)$/);
    if (detail) {
      detailAsked();
      if (failures > 0) {
        failures -= 1;
        return route.fulfill({
          status: 502,
          contentType: "application/json",
          body: JSON.stringify({ success: false, message: "Unable to reach the service." }),
        });
      }
      if (options.pollBeforeDetail) {
        await pollDone;
      }
      return json({
        tool_input: {},
        tool_output: { files: [`from-run-${detail[1]}.tex`], result_bytes: 72 },
        message: null,
        payload_pruned: false,
      });
    }

    if (url.pathname.endsWith("/steps")) {
      const offset = Number(url.searchParams.get("offset") ?? 0);
      return json({ steps: STEPS.slice(offset), total: STEPS.length });
    }

    const one = url.pathname.match(/\/agent\/tasks\/(\d+)$/);
    if (one) {
      const id = Number(one[1]);
      if (options.pollBeforeDetail && id === RUNNING_ID) {
        // Held until a payload is on the wire: that is the window in which
        // writing this run back used to orphan the row's fetch.
        pollArrived();
        await detailRequested;
        await json(task(id, { status: "running", finished_at: null }));
        pollAnswered();
        return;
      }
      return json(id === RUNNING_ID ? task(id, { status: "running", finished_at: null }) : task(id));
    }

    if (url.pathname.endsWith("/diff")) {
      return json({ files: [] });
    }

    return json(null);
  });

  return { pollSeen };
}

async function openPanel(page: Page) {
  const created = await page.request.post("/api/projects", {
    data: { name: "Agent Detail", template_id: "academic" },
  });
  expect(created.ok()).toBe(true);
  const projectId = (await created.json()).data.id as number;

  await page.goto(`/project/${projectId}`);
  // Monaco only mounts on the client, so it stands in for "hydrated".
  await expect(page.locator(".monaco-editor").first()).toBeVisible({ timeout: 30_000 });
  await page.getByRole("button", { name: "Agent", exact: true }).click();
  return page.getByRole("complementary", { name: "Agent" });
}

/** Expands the tool row of one named message, which fetches its payload. */
async function openToolRow(panel: ReturnType<Page["getByRole"]>, id: number) {
  const message = panel.locator(`[data-agent-message='${id}']`);
  await message.locator("[data-agent-tool-group]").getByText("1 tool call").click();
  const row = message.locator("[data-agent-step='2']");
  await row.getByText("list_files").click();
  return row;
}

test.describe("agent step detail @backend", () => {
  test.beforeEach(async ({ page }) => {
    await signInAsNewUser(page, "agent-detail");
  });

  test("keeps each message's payload to its own row", async ({ page, proof }) => {
    const { pollSeen } = await stubAgent(page, { pollBeforeDetail: true });

    const panel = await openPanel(page);
    // Both messages of the thread, in full, with no click to reveal either.
    await expect(panel.getByLabel("Agent transcript")).toHaveCount(2);
    await expect(panel.getByText(`run ${PICKED_ID}`)).toBeVisible();

    // Only once the running message's poll is genuinely on the wire: a request
    // in flight is what used to decide which run a payload was filed under.
    await pollSeen;

    const earlier = await openToolRow(panel, PICKED_ID);
    await expect(earlier).toContainText(`from-run-${PICKED_ID}.tex`);
    await expect(earlier).not.toContainText("Loading...");

    const newest = await openToolRow(panel, RUNNING_ID);
    await expect(newest).toContainText(`from-run-${RUNNING_ID}.tex`);

    // The same seq in both messages, two different payloads, neither row
    // wearing the other's.
    await expect(earlier).not.toContainText(`from-run-${RUNNING_ID}.tex`);
    await proof("both messages' payloads, each its own");
  });

  test("offers a retry when a payload fetch fails", async ({ page, proof }) => {
    await stubAgent(page, { failDetails: 1 });

    const panel = await openPanel(page);
    await expect(panel.getByLabel("Agent transcript")).toHaveCount(2);

    const row = await openToolRow(panel, RUNNING_ID);

    // A blip says so and leaves a way out, rather than claiming the step had
    // no payload or spinning for ever.
    await expect(row).toContainText("Unable to reach the service.");
    await proof("failed payload with a retry");

    await row.getByRole("button", { name: "Retry" }).click();

    await expect(row).toContainText(`from-run-${RUNNING_ID}.tex`);
    await proof("payload after the retry");
  });
});
