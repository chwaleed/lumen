import type { Page } from "@playwright/test";
import { signInAsNewUser } from "../support/auth";
import { expect, test } from "../support/test-base";

/**
 * A row's payload survives the things that used to strand it on "Loading...".
 *
 * Both tests are about one bug: `details` used to hold `null` for "fetch in
 * flight" and use that same value as the dedupe guard, so any fetch the store
 * abandoned left a row spinning with nothing on the wire and no way to ask
 * again. The trigger in the wild was a late poll for the run the picker had
 * just moved off, which wrote that run back over the chosen one -- the
 * ordering this spec pins down by hand, because wall-clock delays made it a
 * coin flip.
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

/** Opens an earlier message of the thread, which loads its transcript. */
async function pickRun(panel: ReturnType<Page["getByRole"]>, id: number) {
  await panel.locator(`[data-agent-message='${id}']`).getByRole("button").click();
}

async function openToolRow(panel: ReturnType<Page["getByRole"]>) {
  await panel.locator("[data-agent-tool-group]").getByText("1 tool call").click();
  const row = panel.locator("[data-agent-step='2']");
  await row.getByText("list_files").click();
  return row;
}

test.describe("agent step detail @backend", () => {
  test.beforeEach(async ({ page }) => {
    await signInAsNewUser(page, "agent-detail");
  });

  test("shows a payload fetched while an older poll is still in flight", async ({
    page,
    proof,
  }) => {
    const { pollSeen } = await stubAgent(page, { pollBeforeDetail: true });

    const panel = await openPanel(page);
    await expect(panel.getByText("Looking around first.")).toBeVisible();

    // Switch only once that poll is genuinely on the wire; otherwise the
    // store's own pre-request guard stops it and there is no race to test.
    await pollSeen;
    await pickRun(panel, PICKED_ID);
    const row = await openToolRow(panel);

    // The run the user picked, not the one that was polling, and not a
    // spinner that outlived its request.
    await expect(row).toContainText(`from-run-${PICKED_ID}.tex`);
    await expect(row).not.toContainText("Loading...");
    await expect(panel.getByText(`run ${PICKED_ID}`)).toBeVisible();
    await proof("payload of the picked run after a late poll");
  });

  test("offers a retry when a payload fetch fails", async ({ page, proof }) => {
    await stubAgent(page, { failDetails: 1 });

    const panel = await openPanel(page);
    await expect(panel.getByText("Looking around first.")).toBeVisible();

    const row = await openToolRow(panel);

    // A blip says so and leaves a way out, rather than claiming the step had
    // no payload or spinning for ever.
    await expect(row).toContainText("Unable to reach the service.");
    await proof("failed payload with a retry");

    await row.getByRole("button", { name: "Retry" }).click();

    await expect(row).toContainText(`from-run-${RUNNING_ID}.tex`);
    await proof("payload after the retry");
  });
});
