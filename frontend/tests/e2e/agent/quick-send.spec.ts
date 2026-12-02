import type { Page } from "@playwright/test";
import { signInAsNewUser } from "../support/auth";
import { expect, test } from "../support/test-base";

/**
 * The floating chat is the quick way to send a message, so the thing worth
 * proving is the hand-off: it starts a real run and then opens the side panel
 * on the Agent tab, where the step list, the totals and the review live.
 *
 * With a passage selected it must start nothing instead: that is a single AI
 * call for the quick-edit endpoint, not a plan/act/observe loop with tools and
 * compiles.
 *
 * The agent endpoints are stubbed in the browser (the project route is a Server
 * Component, so the project itself still needs the API). A finished run would
 * need a model call, which no test makes.
 */

function task(overrides: Record<string, unknown> = {}) {
  return {
    id: 11,
    status: "running",
    mode: "review",
    prompt: "Tighten the introduction.",
    iterations_used: 1,
    max_iterations: 25,
    compiles_used: 0,
    max_compiles: 20,
    tokens_used: 0,
    max_tokens: 2_000_000,
    cost_microdollars: 4200,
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

/** Fakes the agent endpoints and records what was submitted. */
async function stubAgent(page: Page) {
  const submitted: Record<string, unknown>[] = [];
  const world: { task: Record<string, unknown> | null } = { task: null };

  await page.route("**/api/projects/*/agent/**", async (route) => {
    const url = new URL(route.request().url());
    const json = (data: unknown) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ success: true, message: "ok", data }),
      });

    if (url.pathname.endsWith("/agent/tasks")) {
      if (route.request().method() === "POST") {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        submitted.push(body);
        world.task = task({ prompt: body.prompt, mode: body.mode });
        return json(world.task);
      }
      return json(world.task ? [world.task] : []);
    }

    if (/\/agent\/tasks\/\d+$/.test(url.pathname)) {
      return json(world.task);
    }

    if (url.pathname.endsWith("/steps")) {
      return json({ steps: [], total: 0 });
    }

    return json({ files: [] });
  });

  return submitted;
}

async function openEditor(page: Page, projectId: number) {
  await page.goto(`/project/${projectId}`);
  // Monaco only ever mounts on the client, so its presence stands in for
  // "hydrated" -- a painted button is clickable before React attaches.
  await expect(page.locator(".monaco-editor").first()).toBeVisible({ timeout: 30_000 });
}

/** Drags across a line of the document, which is what reveals the popup. */
async function selectFirstLine(page: Page) {
  const line = page.locator(".monaco-editor .view-line").first();
  const box = await line.boundingBox();
  expect(box).not.toBeNull();

  await page.mouse.move(box!.x + 2, box!.y + box!.height / 2);
  await page.mouse.down();
  await page.mouse.move(box!.x + box!.width, box!.y + box!.height / 2, { steps: 8 });
  await page.mouse.up();
}

test.describe("floating ai chat @backend", () => {
  let projectId: number;

  test.beforeEach(async ({ page }) => {
    await signInAsNewUser(page, "quick-send");
    const created = await page.request.post("/api/projects", {
      data: { name: "Quick Send Project", template_id: "academic" },
    });
    expect(created.ok()).toBe(true);
    projectId = (await created.json()).data.id as number;
  });

  test("starts a run and hands off to the agent panel", async ({ page, proof }) => {
    const submitted = await stubAgent(page);
    await openEditor(page, projectId);

    // The sidebar starts on Files, so the panel is genuinely not showing yet.
    await expect(page.getByRole("complementary", { name: "Agent" })).toHaveCount(0);

    await page.getByRole("button", { name: "Ask AI" }).click();
    const input = page.getByPlaceholder("Ask AI to edit or chat with doc...");
    await input.fill("Tighten the introduction.");
    await proof("quick prompt typed in the floating chat");

    await page.getByRole("button", { name: "Send to agent" }).click();

    // The run is real, and the mode came from the panel's own toggle.
    expect(submitted[0]).toEqual({ prompt: "Tighten the introduction.", mode: "review" });

    // The hand-off: the panel is open on the Agent tab and reporting the run.
    const panel = page.getByRole("complementary", { name: "Agent" });
    await expect(panel).toBeVisible();
    await expect(panel.getByText("Tighten the introduction.")).toBeVisible();
    await expect(panel.getByText("Running")).toBeVisible();
    await expect(panel.getByLabel("Run totals")).toContainText("1/25");

    // The quick box got out of the way: collapsed, cleared, and the prompt is
    // recoverable from its history rather than retyped.
    await expect(input).toHaveCount(0);
    await page.getByRole("button", { name: "Ask AI" }).click();
    await expect(page.getByPlaceholder("Ask AI to edit or chat with doc...")).toHaveValue("");
    await page.getByRole("button", { name: "Prompt history" }).click();
    await expect(page.getByRole("menuitem", { name: "Tighten the introduction." })).toBeVisible();
    await proof("run reported in the panel, quick box reset");
  });

  test("starts no run for a selected passage", async ({ page, proof }) => {
    const submitted = await stubAgent(page);
    await openEditor(page, projectId);

    await selectFirstLine(page);
    await page.getByRole("button", { name: "Rewrite" }).click();

    // The action still writes its prefixed prompt into the floating chat.
    const input = page.getByPlaceholder("Ask AI to edit or chat with doc...");
    await expect(input).toHaveValue(/^Rewrite this selection:/);
    await proof("selection action prefilled the floating chat");

    await input.press("Enter");

    // And submitting it starts nothing: rewriting one sentence is a single AI
    // call for the quick-edit endpoint, not a full agent run. The box falls
    // through untouched, which is what that call will pick up.
    await expect(input).toHaveValue(/^Rewrite this selection:/);
    await page.waitForTimeout(500);
    expect(submitted).toHaveLength(0);
    await expect(page.getByRole("complementary", { name: "Agent" })).toHaveCount(0);
    await proof("selection left for the quick-edit path, no run started");
  });
});
