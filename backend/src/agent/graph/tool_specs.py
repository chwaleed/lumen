"""The nine tools as the model is told about them.

Nothing in Phase 2 or Phase 3 produced these, and the gap was invisible for a
specific reason worth recording: every test in this phase runs against a stub
that accepts any request, and C21 -- the one test that inspects the request --
asserts only what must be ABSENT (`budget_tokens`, `temperature`, `top_p`,
`top_k`, each a 400 on Opus 5). Absence assertions are cheap to write and catch
the wrong class of mistake. Nothing asserted that the request contains a
`tools` list at all, so `plan` defaulted it to `[]`, the suite stayed green, and
a production run would have met a model that had never been told a single tool
existed.

Descriptions are prescriptive about WHEN to call, not just what the tool does,
because that is what measurably moves a recent model's should-call rate. The
reasoning behind `outline` and `locate` is in the design: roughly 200 headings
at ~10 tokens each means a 300-page thesis's whole structure fits in context,
so no semantic index is needed; and page numbers are decided at typeset time,
so they cannot be searched for -- SyncTeX is the only index that knows them.

Kept beside the graph rather than in `src/agent/tools/`, which stays free of
model-facing concerns: the tools are callables the overlay and the database
understand, and what to tell a model about them is this package's business.
"""
from __future__ import annotations

# `path` is project-relative throughout -- "chapters/intro.tex", never a
# basename and never absolute. Phase 1 learned this the hard way: keying the
# overlay on basenames collapsed chapters/intro.tex and appendix/intro.tex into
# one row, so two files shared one staged edit.
_PATH = {
    "type": "string",
    "description": "Project-relative path, e.g. 'chapters/intro.tex'. "
                   "Not a bare filename and not an absolute path.",
}

TOOL_SPECS: list[dict] = [
    {
        "name": "list_files",
        "description": "List every source file in the project with its size. "
                       "Call this first in a run, before guessing at a path: it "
                       "is the only tool that shows what exists.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "outline",
        "description": "The document's heading structure across all files -- "
                       "every \\chapter, \\section and \\subsection with its "
                       "file and line. Call this before searching or reading "
                       "whole files: a 300-page thesis's entire structure costs "
                       "about 2,000 tokens here, and it gives you the line "
                       "numbers `search`'s `scope` needs.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "read_file",
        "description": "Read one source file. Prefer `outline` then a scoped "
                       "`search` when you are looking for something; read a "
                       "whole file when you need to understand or edit it. A "
                       "file over the configured ceiling is refused rather than "
                       "truncated, so use `offset` and `limit` to page through "
                       "a large one.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": _PATH,
                "offset": {"type": "integer",
                           "description": "First line to return, 1-based."},
                "limit": {"type": "integer",
                          "description": "How many lines to return."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "search",
        "description": "Regular-expression search over the project's source. "
                       "Narrow it: `scope` restricts the search to one section "
                       "(take the path and heading line from `outline`), and "
                       "`path_glob` to matching files. An unnarrowed search on "
                       "a large project returns far more than you need and "
                       "costs context you will want later.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string",
                            "description": "Python regular expression."},
                "scope": {
                    "type": "array",
                    "description": "Restrict to one section, as "
                                   "[path, heading_line]. `heading_line` must "
                                   "be a line `outline` reported as a heading.",
                    # `prefixItems`, NOT `items: [a, b]`. The array form of
                    # `items` is draft-04's tuple syntax; under draft 2020-12
                    # `items` must be a single schema, and the API rejects the
                    # whole request with "tools.3.custom.input_schema: JSON
                    # schema is invalid". That 400 is per-REQUEST, so one bad
                    # schema made every tool call in the system impossible --
                    # and no stub could see it, because a stub does not
                    # validate what it is handed. Only the real run did.
                    "prefixItems": [_PATH, {"type": "integer"}],
                    "minItems": 2,
                    "maxItems": 2,
                },
                "path_glob": {"type": "string",
                              "description": "Glob, e.g. 'chapters/*.tex'."},
                "max_results": {"type": "integer"},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "edit_file",
        "description": "Replace an exact string in one file. `old_string` must "
                       "appear EXACTLY once unless `replace_all` is true -- "
                       "include enough surrounding text to make it unique, and "
                       "the call is refused rather than guessing. The edit is "
                       "staged for review, not written to the project.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": _PATH,
                "old_string": {"type": "string",
                               "description": "Exact text to replace, including "
                                              "whitespace."},
                "new_string": {"type": "string", "description": "Replacement."},
                "replace_all": {
                    "type": "boolean",
                    "description": "Replace every occurrence. Use only when you "
                                   "intend to change all of them.",
                },
            },
            "required": ["path", "old_string", "new_string"],
        },
    },
    {
        "name": "write_file",
        "description": "Stage a NEW file with this content. Refused if the path "
                       "already exists -- edit it with `edit_file` instead. Like "
                       "every edit, this is staged for review.",
        "input_schema": {
            "type": "object",
            "properties": {"path": _PATH, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    },
    {
        "name": "compile",
        "description": "Typeset the project, including your staged edits, and "
                       "return whether it succeeded with an error count. Compile "
                       "after a set of related edits rather than after each one: "
                       "a run has a limited number of compiles and each takes "
                       "real time. Follow it with `read_log` to see what failed.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "read_log",
        "description": "The ranked diagnostics from the most recent compile -- "
                       "file, line and message, worst first. Call this after "
                       "`compile` reports errors. You get parsed diagnostics "
                       "rather than raw log text.",
        "input_schema": {
            "type": "object",
            "properties": {"limit": {"type": "integer",
                                     "description": "How many to return."}},
            "required": [],
        },
    },
    {
        "name": "locate",
        "description": "Which source file and line produced a given PDF page. "
                       "Use this when the user refers to a page number: page "
                       "numbers are decided at typeset time, so they do not "
                       "appear in the source and cannot be searched for. "
                       "Requires a successful compile first.",
        "input_schema": {
            "type": "object",
            "properties": {"page": {"type": "integer",
                                    "description": "1-based PDF page number."}},
            "required": ["page"],
        },
    },
]
