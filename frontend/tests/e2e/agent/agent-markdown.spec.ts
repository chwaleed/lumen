import type { Page } from "@playwright/test";
import { signInAsNewUser } from "../support/auth";
import { expect, test } from "../support/test-base";

/**
 * The agent writes markdown; this is the proof it renders, and that it renders
 * inside 260px.
 *
 * 260px is `defaultSize` on the sidebar panel in editor-workspace.tsx, and it
 * is the whole reason this spec exists rather than a unit test: the parser is
 * covered in `tests/unit/agent/agent-markdown.test.ts`, but "a wide code line
 * does not push the sidebar open" is a layout fact only a browser knows.
 *
 * The message below is the hostile case on purpose -- a 300-character
 * `\begin{...}` line, a path with no spaces in it, raw HTML, and LaTeX macros
 * that a CommonMark renderer would mangle.
 */

const TASK_ID = 42;

const MESSAGE = [
  "## What I changed",
  "",
  "Changed `\\section{Introduction}` to `\\section{Background}` and left",
  "\\textbf{every other macro} alone. The inline math $x^2 + y^2 = z^2$ still",
  "compiles, and `x_1` next to `y_2` kept both subscripts.",
  "",
  "1. read the file",
  "2. edited **one** span",
  "3. marked the ==risky bit== for you",
  "",
  "- the file: `chapters/a-very-long-directory-name/another-long-one/introduction-rewritten.tex`",
  "- the docs: [amsmath](https://ctan.org/pkg/amsmath)",
  "",
  "> the log said: Undefined control sequence",
  "",
  "---",
  "",
  "```latex",
  `\\begin{tabular}{${"l".repeat(40)}} ${"\\textbf{a very wide cell} & ".repeat(10)}\\end{tabular}`,
  "\\\\",
  "```",
  "",
  "<script>alert(1)</script> and <img src=x onerror=alert(2)> are text.",
].join("\n");

function envelope(data: unknown) {
  return JSON.stringify({ success: true, message: "ok", data });
}

/** Just enough of the agent API to put one finished run on screen. */
async function stubFinishedRun(page: Page) {
  const task = {
    id: TASK_ID,
    // Awaiting review, not completed: a settled run is left for recents now,
    // and this spec needs its message on screen without a click first.
    status: "awaiting_review",
    mode: "review",
    model: "claude-opus-5",
    prompt: "Rename the introduction.",
    // A one-off run, so the panel shows it as a thread of one message.
    conversation_id: null,
    iterations_used: 1,
    max_iterations: 25,
    compiles_used: 0,
    max_compiles: 20,
    tokens_used: 1200,
    max_tokens: 2_000_000,
    cost_microdollars: 4200,
    halt_reason: null,
    summary: "Renamed `\\section{Introduction}` and left **everything else** alone.",
    review_expires_at: null,
    undo_available: false,
    created_at: "2026-12-02T10:00:00Z",
    started_at: "2026-12-02T10:00:01Z",
    finished_at: "2026-12-02T10:00:40Z",
  };

  await page.route("**/api/projects/*/agent/**", async (route) => {
    const url = new URL(route.request().url());
    const json = (data: unknown) =>
      route.fulfill({ status: 200, contentType: "application/json", body: envelope(data) });

    if (url.pathname.endsWith("/agent/conversations")) {
      return json([]);
    }
    if (url.pathname.endsWith("/agent/tasks")) {
      return json([task]);
    }
    if (url.pathname.endsWith("/diff")) {
      return json({ files: [] });
    }
    if (url.pathname.endsWith("/steps")) {
      // `offset` has to be honoured, not ignored: the store appends what it
      // gets, and in dev React mounts the effect twice.
      if (Number(url.searchParams.get("offset") ?? 0) > 0) {
        return json({ steps: [], total: 1 });
      }
      return json({
        steps: [
          {
            seq: 1,
            node: "plan",
            iteration: 1,
            tool_name: null,
            summary: null,
            message: MESSAGE,
            error: null,
            duration_ms: 2140,
            cost_microdollars: 4200,
            created_at: "2026-12-02T10:00:01Z",
          },
        ],
        total: 1,
      });
    }
    return json(task);
  });
}

async function openPanel(page: Page) {
  const created = await page.request.post("/api/projects", {
    data: { name: "Agent Markdown", template_id: "academic" },
  });
  expect(created.ok()).toBe(true);
  const projectId = (await created.json()).data.id as number;

  await page.goto(`/project/${projectId}`);
  // Monaco only mounts on the client, so its presence stands in for hydrated.
  await expect(page.locator(".monaco-editor").first()).toBeVisible({ timeout: 30_000 });
  await page.getByRole("button", { name: "Agent", exact: true }).click();
  return page.getByRole("complementary", { name: "Agent" });
}

test.describe("agent markdown @backend", () => {
  // The sidebar takes a share of the workspace, so a narrow desktop viewport
  // is what puts it under 260px. 1024 keeps it desktop (`usePanelSizing`
  // switches to the mobile overlay at 768) and lands the panel near 230px,
  // which is the width the assertions below hold it to.
  test.use({ viewport: { width: 1024, height: 900 } });

  test.beforeEach(async ({ page }) => {
    await signInAsNewUser(page, "agent-markdown");
    await stubFinishedRun(page);
  });

  test("renders the agent's markdown inside the 260px sidebar", async ({ page, proof }) => {
    const panel = await openPanel(page);

    // Every feature the system prompt promises the model it has.
    await expect(panel.getByRole("heading", { name: "What I changed" })).toBeVisible();
    await expect(panel.locator("ol.list-decimal")).toContainText("read the file");
    await expect(panel.locator("ul.list-disc")).toContainText("the file:");
    await expect(panel.locator("mark")).toHaveText("risky bit");
    await expect(panel.locator("strong").first()).toBeVisible();
    await expect(panel.locator("blockquote")).toContainText("Undefined control sequence");
    await expect(panel.locator("hr")).toBeVisible();
    await expect(panel.locator("pre")).toBeVisible();

    // The link is rendered, and only because its scheme is http(s).
    const link = panel.getByRole("link", { name: "amsmath" });
    await expect(link).toHaveAttribute("href", "https://ctan.org/pkg/amsmath");
    await expect(link).toHaveAttribute("rel", "noopener noreferrer");

    await proof("agent markdown at the default sidebar width");

    // The panel is inside 260px, and nothing in the message widened it.
    const width = await panel.evaluate((node) => node.getBoundingClientRect().width);
    expect(width).toBeLessThanOrEqual(260);
    expect(
      await panel.evaluate((node) => node.scrollWidth - node.clientWidth)
    ).toBeLessThanOrEqual(0);

    // And the page does not scroll sideways either.
    const bodyOverflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth
    );
    expect(bodyOverflow).toBeLessThanOrEqual(0);

    // The wide `\begin{tabular}` line scrolls inside its own box instead.
    const code = await panel.locator("pre").evaluate(
      (node, limit) => ({
        scrolls: node.scrollWidth > node.clientWidth,
        within: node.clientWidth <= limit,
      }),
      width
    );
    expect(code).toEqual({ scrolls: true, within: true });

    // A path with no spaces in it wraps rather than widening anything.
    const longPath = panel.locator("code", { hasText: "introduction-rewritten.tex" });
    const pathBox = await longPath.evaluate((node) => node.getBoundingClientRect().width);
    expect(pathBox).toBeLessThanOrEqual(width);
  });

  test("shows LaTeX and raw HTML as the text they are", async ({ page, proof }) => {
    const panel = await openPanel(page);
    const transcript = panel.getByLabel("Agent transcript");

    // Verbatim: nothing escaped a backslash, a brace or a dollar away. `\\`
    // in particular is LaTeX's line break and CommonMark would halve it.
    await expect(transcript).toContainText("\\section{Introduction}");
    await expect(transcript).toContainText("\\textbf{every other macro}");
    await expect(transcript).toContainText("$x^2 + y^2 = z^2$");
    await expect(panel.locator("pre")).toContainText("\\\\");

    // Untrusted model output: a tool result can quote a document the user
    // never wrote, so markup in a message is text and never an element.
    await expect(transcript).toContainText("<script>alert(1)</script>");
    await expect(panel.locator("script")).toHaveCount(0);
    await expect(panel.locator("img")).toHaveCount(0);

    // The run's summary is markdown too -- it is the line people read.
    await expect(panel.getByText("\\section{Introduction}").last()).toBeVisible();

    await proof("latex and html survive as text");
  });
});
