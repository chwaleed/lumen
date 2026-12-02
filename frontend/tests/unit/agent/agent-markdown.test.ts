import { describe, expect, it } from "bun:test";
import {
  parseInline,
  parseMarkdown,
} from "@/app/project/[id]/components/agent-panel/agent-markdown";

const SOURCE = "app/project/[id]/components/agent-panel/agent-markdown.tsx";

describe("parseMarkdown", () => {
  it("keeps a fenced block whole, with its language", () => {
    const blocks = parseMarkdown("Here:\n```latex\n\\section{Intro}\n\n\\label{intro}\n```\nDone.");

    expect(blocks.map((block) => block.kind)).toEqual(["paragraph", "code", "paragraph"]);
    expect(blocks[1]).toEqual({
      kind: "code",
      language: "latex",
      // The blank line inside the fence is content, not a block break.
      text: "\\section{Intro}\n\n\\label{intro}",
    });
  });

  it("renders an unterminated fence rather than swallowing the rest", () => {
    // A cancelled run leaves exactly this.
    const blocks = parseMarkdown("```\nhalf a script");

    expect(blocks).toEqual([{ kind: "code", language: null, text: "half a script" }]);
  });

  it("reads headings at their level", () => {
    expect(parseMarkdown("## What I changed")).toEqual([
      { kind: "heading", level: 2, text: "What I changed" },
    ]);
  });

  it("collects consecutive bullets into one list", () => {
    const blocks = parseMarkdown("- first\n- second\n* third\n\nAfter.");

    expect(blocks[0]).toEqual({ kind: "list", ordered: false, items: ["first", "second", "third"] });
    expect(blocks[1].kind).toBe("paragraph");
  });

  it("keeps an ordered list ordered, and splits when the marker changes", () => {
    // One list per marker kind, or `- a` renders as step 2 of the list above.
    expect(parseMarkdown("1. read\n2. edit\n- aside")).toEqual([
      { kind: "list", ordered: true, items: ["read", "edit"] },
      { kind: "list", ordered: false, items: ["aside"] },
    ]);
  });

  it("reads a blockquote and a horizontal rule", () => {
    expect(parseMarkdown("> log said:\n> missing $\n\n---\n\nnext")).toEqual([
      { kind: "quote", text: "log said:\nmissing $" },
      { kind: "rule" },
      { kind: "paragraph", text: "next" },
    ]);
  });

  it("joins wrapped lines into one paragraph and splits on the blank line", () => {
    const blocks = parseMarkdown("one\ntwo\n\nthree");

    expect(blocks).toEqual([
      { kind: "paragraph", text: "one\ntwo" },
      { kind: "paragraph", text: "three" },
    ]);
  });

  it("holds empty text", () => {
    expect(parseMarkdown("")).toEqual([]);
  });
});

describe("parseInline", () => {
  it("reads code, bold, italic and highlight", () => {
    expect(parseInline("a `b` **c** *d* ==e==")).toEqual([
      { kind: "text", text: "a " },
      { kind: "code", text: "b" },
      { kind: "text", text: " " },
      { kind: "strong", text: "c" },
      { kind: "text", text: " " },
      { kind: "em", text: "d" },
      { kind: "text", text: " " },
      { kind: "mark", text: "e" },
    ]);
  });

  it("reads an http link", () => {
    expect(parseInline("see [the log](https://ctan.org/pkg/amsmath)")).toEqual([
      { kind: "text", text: "see " },
      { kind: "link", text: "the log", href: "https://ctan.org/pkg/amsmath" },
    ]);
  });
});

/**
 * The model's text is UNTRUSTED. A tool result hands it a document the user
 * never wrote, and whatever is in there can be quoted straight back into a
 * message.
 */
describe("untrusted model output", () => {
  it("never hands the DOM raw markup", async () => {
    // The structural guarantee, not a sanitiser: parsing yields data and
    // rendering yields a React tree, so there is nothing to inject into.
    const source = await Bun.file(new URL(`../../../${SOURCE}`, import.meta.url)).text();

    expect(source).not.toInclude("dangerouslySetInnerHTML");
    expect(source).not.toInclude("innerHTML");
  });

  it("treats a script tag as the text it is", () => {
    const attack = '<script>alert(1)</script><img src=x onerror="alert(2)">';

    expect(parseMarkdown(attack)).toEqual([{ kind: "paragraph", text: attack }]);
    expect(parseInline(attack)).toEqual([{ kind: "text", text: attack }]);
  });

  it("refuses an executable href and shows it instead", () => {
    // React renders `href="javascript:..."` with a warning and no refusal, so
    // the only thing between a tool result and a click-to-script is this.
    for (const line of [
      "[click](javascript:alert(1))",
      "[x](data:text/html;base64,PHNjcmlwdD4=)",
      "[y](vbscript:msgbox)",
      "[z](//evil.example/steal)",
    ]) {
      const spans = parseInline(line);

      expect(spans.every((span) => span.kind === "text")).toBe(true);
      // Nothing is swallowed either: the user still reads what was written.
      expect(spans.map((span) => span.text).join("")).toBe(line);
    }
  });
});

/**
 * Lumen is a LaTeX editor, so the agent's prose is full of backslashes, braces
 * and dollars. Every one of these is a case CommonMark gets wrong: it treats
 * `\` before punctuation as an escape, so `\\` -- LaTeX's line break -- comes
 * out as a single `\`.
 */
describe("LaTeX in prose survives verbatim", () => {
  it("keeps a real run's sentence byte for byte", () => {
    const line = "Changed `\\section{Introduction}` to `\\section{Background}`";

    expect(parseInline(line)).toEqual([
      { kind: "text", text: "Changed " },
      { kind: "code", text: "\\section{Introduction}" },
      { kind: "text", text: " to " },
      { kind: "code", text: "\\section{Background}" },
    ]);
  });

  it("keeps an un-backticked macro, a double backslash and math as plain text", () => {
    for (const line of [
      "\\section{Introduction}",
      "I added \\\\ at the end of the row",
      "the inline math $x^2 + y^2$ now compiles",
      "\\textbf{x} is not bold here",
    ]) {
      expect(parseInline(line)).toEqual([{ kind: "text", text: line }]);
    }
  });

  it("italicises a lone _macro_ but never a subscript pair", () => {
    // `_underscored_` standing alone is emphasis, as in any markdown.
    expect(parseInline("_underscored_")).toEqual([{ kind: "em", text: "underscored" }]);

    // These are the ones that matter: a word-flanked or backslash-flanked
    // underscore is LaTeX, and italicising across it destroys the sentence.
    for (const line of ["x_1 and y_2 both moved", "set \\_escaped\\_ aside", "a_b_c"]) {
      expect(parseInline(line)).toEqual([{ kind: "text", text: line }]);
    }
  });

  it("leaves starred commands alone", () => {
    const line = "\\section*{Abstract} came before \\subsection*{Scope}";

    expect(parseInline(line)).toEqual([{ kind: "text", text: line }]);
  });
});
