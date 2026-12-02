import type { Page } from "@playwright/test";
import { signInAsNewUser } from "../support/auth";
import { expect, test } from "../support/test-base";

/**
 * Submitting the floating box with a passage selected is one AI call, not a
 * run: the replacement lands straight in the document, the agent panel is
 * never opened, and the editor's own undo is the way back.
 *
 * The quick-edit endpoint itself is stubbed in the browser -- the real one
 * costs a model call, which no test makes. Everything on this side of it is
 * real: Monaco's selection, the range the replacement is spliced over, and the
 * single undo step it leaves behind.
 */

const ORIGINAL = "  The results was good.";
const REPLACEMENT = "  The results were good.";

type QuickEditBody = { selection?: string; instruction?: string; path?: string };

/** Fakes the one endpoint and records what the editor sent it. */
async function stubQuickEdit(page: Page, reply: { status: number; body: unknown }) {
  const sent: QuickEditBody[] = [];

  await page.route("**/api/projects/*/agent/quick-edit", async (route) => {
    sent.push(route.request().postDataJSON() as QuickEditBody);
    await route.fulfill({
      status: reply.status,
      contentType: "application/json",
      body: JSON.stringify(reply.body),
    });
  });

  return sent;
}

async function openEditor(page: Page, projectId: number) {
  await page.goto(`/project/${projectId}`);
  // Monaco only ever mounts on the client, so its presence stands in for
  // "hydrated" -- a painted button is clickable before React attaches.
  await expect(page.locator(".monaco-editor").first()).toBeVisible({ timeout: 30_000 });
}

/**
 * Replaces the document with one known line and leaves it all selected.
 *
 * Select-all rather than a drag: the assertion worth making is that the
 * selection crosses the wire *verbatim*, which needs the leading whitespace to
 * be in it, and Monaco's Home key deliberately skips indentation.
 */
async function selectWholeDocument(page: Page) {
  await page.locator(".monaco-editor .view-line").first().click();
  await page.keyboard.press("ControlOrMeta+a");
  await page.keyboard.type(ORIGINAL);
  await expect(page.locator(".monaco-editor").first()).toContainText("The results was good.");
  await page.keyboard.press("ControlOrMeta+a");
}

async function submitPrompt(page: Page, prompt: string) {
  await page.getByRole("button", { name: "Ask AI" }).click();
  const input = page.getByPlaceholder("Ask AI to edit or chat with doc...");
  await input.fill(prompt);
  await input.press("Enter");
}

test.describe("quick edit @backend", () => {
  let projectId: number;

  test.beforeEach(async ({ page }) => {
    await signInAsNewUser(page, "quick-edit");
    const created = await page.request.post("/api/projects", {
      data: { name: "Quick Edit Project", template_id: "academic" },
    });
    expect(created.ok()).toBe(true);
    projectId = (await created.json()).data.id as number;
  });

  test("rewrites the selection in place, undoable in one step", async ({ page, proof }) => {
    const sent = await stubQuickEdit(page, {
      status: 200,
      body: { success: true, message: "Edit ready.", data: { replacement: REPLACEMENT } },
    });
    await openEditor(page, projectId);
    await selectWholeDocument(page);
    await proof("passage selected in the editor");

    await submitPrompt(page, "fix the grammar");

    const editor = page.locator(".monaco-editor").first();
    await expect(editor).toContainText("The results were good.");
    await expect(editor).not.toContainText("results was good");
    await proof("replacement applied over the selection");

    // Verbatim, indentation and all: the replacement is spliced back over an
    // exact range, so a trim here would shift the line.
    expect(sent).toHaveLength(1);
    expect(sent[0]?.selection).toBe(ORIGINAL);
    expect(sent[0]?.instruction).toBe("fix the grammar");

    // Not a run: no task, no panel, nothing to poll.
    await expect(page.getByRole("complementary", { name: "Agent" })).toHaveCount(0);

    // The box cleared and collapsed, with the prompt kept in its history.
    await expect(page.getByPlaceholder("Ask AI to edit or chat with doc...")).toHaveCount(0);
    await page.getByRole("button", { name: "Ask AI" }).click();
    await expect(page.getByPlaceholder("Ask AI to edit or chat with doc...")).toHaveValue("");
    await page.getByRole("button", { name: "Prompt history" }).click();
    await expect(page.getByRole("menuitem", { name: "fix the grammar" })).toBeVisible();
    await page.keyboard.press("Escape");

    // One `executeEdits`, so one Ctrl+Z takes the whole passage back.
    await page.locator(".monaco-editor .view-line").first().click();
    await page.keyboard.press("ControlOrMeta+z");
    await expect(editor).toContainText("The results was good.");
    await proof("one undo restored the original passage");
  });

  test("shows the server's refusal and leaves the document alone", async ({ page, proof }) => {
    await stubQuickEdit(page, {
      status: 429,
      body: {
        success: false,
        message: "You have reached today's AI limit. Try again tomorrow.",
        data: null,
      },
    });
    await openEditor(page, projectId);
    await selectWholeDocument(page);

    await submitPrompt(page, "fix the grammar");

    await expect(page.getByText("You have reached today's AI limit. Try again tomorrow.")).toBeVisible();

    // Untouched, and the prompt is still there to retry rather than retype.
    await expect(page.locator(".monaco-editor").first()).toContainText("The results was good.");
    await expect(page.getByPlaceholder("Ask AI to edit or chat with doc...")).toHaveValue(
      "fix the grammar",
    );
    await proof("refusal surfaced beside the box, document unchanged");

    // Dismissable, so it does not sit over the editor forever.
    await page.getByRole("button", { name: "Dismiss the quick edit error" }).click();
    await expect(page.getByText("You have reached today's AI limit. Try again tomorrow.")).toHaveCount(0);
  });
});
