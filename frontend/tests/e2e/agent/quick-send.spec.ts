import type { Page } from "@playwright/test";
import { signInAsNewUser } from "../support/auth";
import { expect, test } from "../support/test-base";

/**
 * The floating chat is the quick way to send a message, so the thing worth
 * proving is the hand-off: it starts a real run and then opens the side panel
 * on the Agent tab, where the step list, the totals and the review live.
 *
 * Rewriting a selected passage no longer comes through here at all -- it fires
 * from the selection popup and is covered in `tests/e2e/quick-edit`.
 *
 * The agent endpoints are stubbed in the browser (the project route is a Server
 * Component, so the project itself still needs the API). A finished run would
 * need a model call, which no test makes.
 */

const CONVERSATION_ID = 3;

function task(overrides: Record<string, unknown> = {}) {
  return {
    id: 11,
    status: "running",
    mode: "review",
    model: "claude-opus-5",
    prompt: "Tighten the introduction.",
    conversation_id: CONVERSATION_ID,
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

    // A quick send goes through the panel's `submit`, so from a fresh composer
    // it starts a thread before it sends: a passage sent from the editor
    // belongs in the project's chat, not beside it.
    if (url.pathname.endsWith("/agent/conversations")) {
      if (route.request().method() === "POST") {
        const body = route.request().postDataJSON() as { title?: string };
        return json({
          id: CONVERSATION_ID,
          title: body.title ?? null,
          created_at: "2026-12-02T10:00:00Z",
          updated_at: "2026-12-02T10:00:00Z",
        });
      }
      return json([]);
    }

    if (url.pathname.endsWith("/agent/tasks")) {
      if (route.request().method() === "POST") {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        submitted.push(body);
        world.task = task({
          prompt: body.prompt,
          mode: body.mode,
          conversation_id: body.conversation_id,
        });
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

    // The hand-off: the panel is open on the Agent tab and reporting the run.
    const panel = page.getByRole("complementary", { name: "Agent" });
    await expect(panel).toBeVisible();
    await expect(panel.getByText("Tighten the introduction.")).toBeVisible();
    await expect(panel.getByText("Running")).toBeVisible();
    await expect(panel.getByLabel("Run totals")).toContainText("1/25");

    // The run is real, the mode came from the panel's own toggle, and the
    // message went into a thread. Asserted after the panel reports the run,
    // because a quick send is now two calls and the click awaits neither.
    expect(submitted[0]).toEqual({
      prompt: "Tighten the introduction.",
      mode: "review",
      model: "claude-opus-5",
      conversation_id: CONVERSATION_ID,
    });

    // The quick box got out of the way: collapsed, cleared, and the prompt is
    // recoverable from its history rather than retyped.
    await expect(input).toHaveCount(0);
    await page.getByRole("button", { name: "Ask AI" }).click();
    await expect(page.getByPlaceholder("Ask AI to edit or chat with doc...")).toHaveValue("");
    await page.getByRole("button", { name: "Prompt history" }).click();
    await expect(page.getByRole("menuitem", { name: "Tighten the introduction." })).toBeVisible();
    await proof("run reported in the panel, quick box reset");
  });
});
