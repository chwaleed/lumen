"use client";

/**
 * The agent's own text, rendered as markdown.
 *
 * Read-only by design: only the model writes here, so this is a renderer and
 * not an editor. That is why there is no dependency. A markdown *editor*
 * (Tiptap, Lexical, ProseMirror) is hundreds of KB of selection, toolbar and
 * document-model machinery for text nobody ever types into; a markdown
 * *library* (react-markdown pulls unified + remark + mdast, ~60KB min) would
 * also be actively wrong here, because CommonMark eats backslash escapes --
 * `\\`, LaTeX's line break, renders as a single `\` -- and this is a LaTeX
 * editor. Nothing below interprets `\` or `$`, so a macro in prose survives
 * byte for byte.
 *
 * Safety is structural, not a sanitiser pass: parsing produces plain data and
 * rendering produces a React tree, so model output (which can quote a
 * document the user never wrote) reaches the DOM only as text nodes. None of
 * React's raw-HTML escape hatches appear below, and a test greps for them.
 *
 * ponytail: no tables and no syntax highlighting. A table is unreadable at
 * 260px, and highlighting needs shiki or prism plus a grammar per language.
 * Add either when reading code in the sidebar becomes the point rather than
 * skimming what the agent did.
 */

export type MarkdownBlock =
  | { kind: "code"; language: string | null; text: string }
  | { kind: "heading"; level: number; text: string }
  | { kind: "list"; ordered: boolean; items: string[] }
  | { kind: "quote"; text: string }
  | { kind: "rule" }
  | { kind: "paragraph"; text: string };

const FENCE = /^```\s*(\S+)?\s*$/;
const HEADING = /^(#{1,4})\s+(.*)$/;
const RULE = /^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/;
const BULLET = /^\s*(?:[-*+]|\d+[.)])\s+/;
const ORDERED = /^\s*\d+[.)]\s+/;
const QUOTE = /^\s*>\s?/;

/** Blocks, in source order. Exported pure so the parsing is unit-tested. */
export function parseMarkdown(source: string): MarkdownBlock[] {
  const lines = source.split("\n");
  const blocks: MarkdownBlock[] = [];
  let index = 0;

  const breaksParagraph = (line: string) =>
    line.trim() === "" ||
    FENCE.test(line.trim()) ||
    HEADING.test(line) ||
    RULE.test(line) ||
    BULLET.test(line) ||
    QUOTE.test(line);

  while (index < lines.length) {
    const line = lines[index];
    const fence = FENCE.exec(line.trim());

    if (fence) {
      const body: string[] = [];
      index += 1;
      while (index < lines.length && !lines[index].trim().startsWith("```")) {
        body.push(lines[index]);
        index += 1;
      }
      // Past the closing fence, or past the end: an unterminated block still
      // renders, because a run that was cancelled mid-sentence leaves one.
      index += 1;
      blocks.push({ kind: "code", language: fence[1] ?? null, text: body.join("\n") });
      continue;
    }

    // Before BULLET: `---` would otherwise have to be excluded from it.
    if (RULE.test(line)) {
      blocks.push({ kind: "rule" });
      index += 1;
      continue;
    }

    const heading = HEADING.exec(line);
    if (heading) {
      blocks.push({ kind: "heading", level: heading[1].length, text: heading[2] });
      index += 1;
      continue;
    }

    if (BULLET.test(line)) {
      // One list per marker kind, so `- a` followed by `1. b` does not render
      // the bullet as an ordinal.
      const ordered = ORDERED.test(line);
      const items: string[] = [];
      while (
        index < lines.length &&
        BULLET.test(lines[index]) &&
        ORDERED.test(lines[index]) === ordered
      ) {
        items.push(lines[index].replace(BULLET, ""));
        index += 1;
      }
      blocks.push({ kind: "list", ordered, items });
      continue;
    }

    if (QUOTE.test(line)) {
      const text: string[] = [];
      while (index < lines.length && QUOTE.test(lines[index])) {
        text.push(lines[index].replace(QUOTE, ""));
        index += 1;
      }
      blocks.push({ kind: "quote", text: text.join("\n") });
      continue;
    }

    if (line.trim() === "") {
      index += 1;
      continue;
    }

    const text: string[] = [];
    while (index < lines.length && !breaksParagraph(lines[index])) {
      text.push(lines[index]);
      index += 1;
    }
    blocks.push({ kind: "paragraph", text: text.join("\n") });
  }

  return blocks;
}

export type InlineSpan =
  | { kind: "text"; text: string }
  | { kind: "code"; text: string }
  | { kind: "strong"; text: string }
  | { kind: "em"; text: string }
  | { kind: "mark"; text: string }
  | { kind: "link"; text: string; href: string };

/**
 * One flat pass. The spans do not nest, because `**bold `code`**` is not worth
 * a nesting parser and reads fine as the outer span alone.
 *
 * The lookarounds on single-character emphasis are the LaTeX clause, not
 * pedantry about CommonMark: without them `x_1 and y_2` italicises "1 and y",
 * and `\section*{A} ... \subsection*{B}` italicises the span between the two
 * stars. Requiring the opening delimiter to follow neither a word character
 * nor a backslash rejects both while still reading `_emphasis_` as emphasis.
 */
const INLINE = new RegExp(
  [
    "`[^`\\n]+`", // inline code
    "\\*\\*[^*\\n]+\\*\\*", // bold
    "==[^=\\n]+==", // highlight
    "\\[[^\\]\\n]+\\]\\([^)\\s]+\\)", // link
    "(?<![\\w\\\\])([*_])(?!\\s)[^*_\\n]+\\1(?!\\w)", // italic
  ].join("|"),
  "g"
);

const LINK = /^\[([^\]]+)\]\((\S+)\)$/;

/**
 * Only schemes that cannot execute. React renders `href="javascript:..."`
 * with a warning and no refusal, so this is the thing stopping a link in a
 * tool result from being a click away from script. A rejected href is not
 * dropped -- the span falls back to text, so the user still sees it.
 */
const SAFE_HREF = /^(?:https?:\/\/|mailto:)/i;

/** Spans, in source order. Exported pure so the inline rules are unit-tested. */
export function parseInline(source: string): InlineSpan[] {
  const spans: InlineSpan[] = [];
  let last = 0;

  const text = (value: string) => {
    if (value !== "") {
      spans.push({ kind: "text", text: value });
    }
  };

  for (const match of source.matchAll(INLINE)) {
    const raw = match[0];
    text(source.slice(last, match.index));
    last = match.index + raw.length;

    if (raw.startsWith("`")) {
      spans.push({ kind: "code", text: raw.slice(1, -1) });
    } else if (raw.startsWith("**")) {
      spans.push({ kind: "strong", text: raw.slice(2, -2) });
    } else if (raw.startsWith("==")) {
      spans.push({ kind: "mark", text: raw.slice(2, -2) });
    } else if (raw.startsWith("[")) {
      const link = LINK.exec(raw);
      if (link && SAFE_HREF.test(link[2])) {
        spans.push({ kind: "link", text: link[1], href: link[2] });
      } else {
        text(raw);
      }
    } else {
      spans.push({ kind: "em", text: raw.slice(1, -1) });
    }
  }

  text(source.slice(last));
  return spans;
}

function Inline({ source }: { source: string }) {
  return parseInline(source).map((span, key) => {
    switch (span.kind) {
      case "code":
        return (
          <code key={key} className="rounded bg-muted px-1 font-mono text-[0.9em] text-foreground">
            {span.text}
          </code>
        );
      case "strong":
        return (
          <strong key={key} className="font-semibold">
            {span.text}
          </strong>
        );
      case "em":
        return <em key={key}>{span.text}</em>;
      case "mark":
        return (
          <mark key={key} className="rounded bg-highlight px-0.5 text-highlight-foreground">
            {span.text}
          </mark>
        );
      case "link":
        return (
          <a
            key={key}
            href={span.href}
            target="_blank"
            rel="noopener noreferrer"
            className="text-primary underline underline-offset-2"
          >
            {span.text}
          </a>
        );
      default:
        return span.text;
    }
  });
}

// h1..h4 all land in the h3..h6 range: the sidebar's own "Agent" is the h2, so
// a heading in a message must not outrank it.
const HEADING_CLASS = [
  "text-sm font-semibold",
  "text-xs font-semibold",
  "text-xs font-medium",
  "text-xs font-medium text-muted-foreground",
];

export function AgentMarkdown({ source }: { source: string }) {
  // Every block wraps or scrolls: the panel is the left sidebar's agent tab at
  // ~260px and must never be pushed wider by a long path or a wide code line.
  return (
    <div className="min-w-0 space-y-1.5 text-xs leading-relaxed text-foreground">
      {parseMarkdown(source).map((block, key) => {
        switch (block.kind) {
          case "code":
            // `whitespace-pre` with its own scroller, not `pre-wrap`: a
            // wrapped `\begin{...}` line is harder to read than a scrolled
            // one, and either way the sidebar keeps its width.
            return (
              <pre
                key={key}
                className="max-h-64 overflow-auto whitespace-pre rounded-lg border border-border bg-muted/40 p-2 font-mono text-[0.7rem] leading-relaxed"
              >
                {block.text}
              </pre>
            );
          case "heading": {
            const Tag = `h${Math.min(block.level + 2, 6)}` as "h3";
            return (
              <Tag key={key} className={`break-words ${HEADING_CLASS[block.level - 1]}`}>
                <Inline source={block.text} />
              </Tag>
            );
          }
          case "list": {
            const Tag = block.ordered ? "ol" : "ul";
            return (
              <Tag
                key={key}
                className={`space-y-0.5 pl-4 ${block.ordered ? "list-decimal" : "list-disc"}`}
              >
                {block.items.map((item, itemKey) => (
                  <li key={itemKey} className="break-words">
                    <Inline source={item} />
                  </li>
                ))}
              </Tag>
            );
          }
          case "quote":
            return (
              <blockquote
                key={key}
                className="border-l-2 border-border pl-2 whitespace-pre-wrap break-words text-muted-foreground"
              >
                <Inline source={block.text} />
              </blockquote>
            );
          case "rule":
            return <hr key={key} className="border-border" />;
          default:
            return (
              <p key={key} className="whitespace-pre-wrap break-words">
                <Inline source={block.text} />
              </p>
            );
        }
      })}
    </div>
  );
}
