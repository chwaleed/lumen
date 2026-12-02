import type { Page } from "@playwright/test";
import { signInAsNewUser } from "../support/auth";
import { expect, test } from "../support/test-base";

/**
 * Selecting a passage and asking for a rewrite is one AI call, not a run: the
 * replacement lands straight in the document, the floating chat box is never
 * involved, the agent panel is never opened, and the editor's own undo is the
 * way back. Progress, cancel and refusals all render in the popup at the
 * selection, which is where the user asked.
 *
 * The quick-edit endpoint itself is stubbed in the browser -- the real one
 * costs a model call, which no test makes. Everything on this side of it is
 * real: Monaco's selection, the range the replacement is spliced over, and the
 * single undo step it leaves behind.
 */

const ORIGINAL = "  The results was good.";
const REPLACEMENT = "  The results were good.";

const CHAT_INPUT = "Ask AI to edit or chat with doc...";

type QuickEditBody = { selection?: string; instruction?: string; path?: string };

type Reply = { status: number; body: unknown; delayMs?: number };

/** Fakes the one endpoint and records what the editor sent it. */
async function stubQuickEdit(page: Page, reply: Reply) {
  const sent: QuickEditBody[] = [];

  await page.route("**/api/projects/*/agent/quick-edit", async (route) => {
    sent.push(route.request().postDataJSON() as QuickEditBody);
    if (reply.delayMs) {
      // Holds the call open so the in-flight progress and its cancel are real.
      await new Promise((resolve) => setTimeout(resolve, reply.delayMs));
    }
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
 * Replaces the document with one known line and drag-selects all of it.
 *
 * A real pointer drag, not Ctrl+A: the popup is shown on Monaco's mouse-up
 * inside the content, and the assertion worth making is that the selection
 * crosses the wire *verbatim*, which needs the leading whitespace in it.
 */
async function selectWholeLine(page: Page) {
  await page.locator(".monaco-editor").first().click();
  await page.keyboard.press("ControlOrMeta+a");
  await page.keyboard.type(ORIGINAL);
  await expect(page.getByText("4 words")).toBeVisible();
  // Monaco's `value` is a controlled prop, so the store round-trip after the
  // last keystroke lands as one more edit -- which moves the cursor and drops
  // whatever was selected. Typing and immediately dragging races it.
  await page.waitForTimeout(500);

  // Found by its text, not by position: Monaco recycles `.view-line` nodes and
  // their DOM order is not the visual one, so `.first()` can hand back a
  // leftover line and the drag then happens in empty space below the document.
  const line = page
    .locator(".monaco-editor .view-line")
    .filter({ hasText: "The results was good." })
    .first();
  await expect(line).toBeVisible();

  // The rendered text's own box, not the line's: a `.view-line` is as wide as
  // the whole content area, and releasing past its edge puts the mouse-up over
  // the preview panel, where Monaco never sees it and the popup never opens.
  const box = await line.locator("> span").first().boundingBox();
  if (!box) {
    throw new Error("the editor line has no rendered text to drag across");
  }

  // From the very left of the line, so the indentation is inside the range, to
  // just past the last character, so the whole line is.
  await page.mouse.move(box.x + 1, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width + 4, box.y + box.height / 2, { steps: 12 });
  await page.mouse.up();

  await expect(page.getByPlaceholder("Enter prompt")).toBeVisible();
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
    await selectWholeLine(page);
    await proof("passage selected, popup offering the rewrite");

    await page.getByRole("button", { name: "Rewrite" }).click();

    const editor = page.locator(".monaco-editor").first();
    await expect(editor).toContainText("The results were good.");
    await expect(editor).not.toContainText("results was good");
    await proof("replacement applied over the selection");

    // Verbatim, indentation and all: the replacement is spliced back over an
    // exact range, so a trim here would shift the line.
    expect(sent).toHaveLength(1);
    expect(sent[0]?.selection).toBe(ORIGINAL);

    // The passage rides in `selection`, never inlined into `instruction` --
    // which is capped at 2000 characters on the server.
    expect(sent[0]?.instruction).not.toContain("results was good");
    expect(sent[0]?.instruction?.length ?? 0).toBeLessThan(200);

    // Not a run, and not the chat box: no panel, nothing to poll, and the
    // floating chat never expanded.
    await expect(page.getByRole("complementary", { name: "Agent" })).toHaveCount(0);
    await expect(page.getByPlaceholder(CHAT_INPUT)).toHaveCount(0);

    // One `executeEdits`, so one Ctrl+Z takes the whole passage back.
    await editor.click();
    await page.keyboard.press("ControlOrMeta+z");
    await expect(editor).toContainText("The results was good.");
    await proof("one undo restored the original passage");
  });

  test("sends a custom prompt as the instruction", async ({ page }) => {
    const sent = await stubQuickEdit(page, {
      status: 200,
      body: { success: true, message: "Edit ready.", data: { replacement: REPLACEMENT } },
    });
    await openEditor(page, projectId);
    await selectWholeLine(page);

    const input = page.getByPlaceholder("Enter prompt");
    await input.fill("fix the grammar");
    await input.press("Enter");

    await expect(page.locator(".monaco-editor").first()).toContainText("The results were good.");
    expect(sent[0]?.instruction).toBe("fix the grammar");
    expect(sent[0]?.selection).toBe(ORIGINAL);
    await expect(page.getByPlaceholder(CHAT_INPUT)).toHaveCount(0);
  });

  test("cancels an in-flight rewrite and leaves the document alone", async ({ page, proof }) => {
    await stubQuickEdit(page, {
      status: 200,
      body: { success: true, message: "Edit ready.", data: { replacement: REPLACEMENT } },
      delayMs: 10_000,
    });
    await openEditor(page, projectId);
    await selectWholeLine(page);

    await page.getByRole("button", { name: "Rewrite" }).click();

    // The progress sits at the selection, with its cross beside it.
    const cancel = page.getByRole("button", { name: "Cancel the quick edit" });
    await expect(page.getByText("Rewriting selection...")).toBeVisible();
    await expect(cancel).toBeVisible();
    await proof("inline progress and cancel at the selection");

    await cancel.click();

    // Nothing applied, nothing reported: a cancel is a user action, not an
    // error. The passage is exactly as it was, and still selected.
    await expect(page.getByText("Rewriting selection...")).toHaveCount(0);
    await expect(page.locator(".monaco-editor").first()).toContainText("The results was good.");
    await expect(page.locator(".monaco-editor").first()).not.toContainText("results were good");
    await expect(page.getByRole("button", { name: "Dismiss the quick edit error" })).toHaveCount(0);
    await expect(page.locator(".monaco-editor .selected-text").first()).toBeVisible();
    await proof("cancelled, document untouched and selection intact");

    // Well past the stub's delay: the reply must never land.
    await page.waitForTimeout(1_500);
    await expect(page.locator(".monaco-editor").first()).toContainText("The results was good.");
  });

  test("shows the server's refusal beside the selection", async ({ page, proof }) => {
    await stubQuickEdit(page, {
      status: 429,
      body: {
        success: false,
        message: "You have reached today's AI limit. Try again tomorrow.",
        data: null,
      },
    });
    await openEditor(page, projectId);
    await selectWholeLine(page);

    await page.getByRole("button", { name: "Rewrite" }).click();

    await expect(
      page.getByText("You have reached today's AI limit. Try again tomorrow."),
    ).toBeVisible();

    // Untouched, and the popup is still up to retry from.
    await expect(page.locator(".monaco-editor").first()).toContainText("The results was good.");
    await expect(page.getByPlaceholder("Enter prompt")).toBeVisible();
    await expect(page.getByPlaceholder(CHAT_INPUT)).toHaveCount(0);
    await proof("refusal surfaced at the selection, document unchanged");

    // Dismissable, so it does not sit over the editor forever.
    await page.getByRole("button", { name: "Dismiss the quick edit error" }).click();
    await expect(
      page.getByText("You have reached today's AI limit. Try again tomorrow."),
    ).toHaveCount(0);
  });
});
