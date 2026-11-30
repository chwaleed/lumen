"""The two write tools. Thin over Phase 1's staging, which owns the hard part."""
from __future__ import annotations

from dataclasses import dataclass

from sqlmodel import Session

from src.agent.models import AgentTask
from src.agent.overlay import (
    OverlayError,
    stage_create,
    stage_edit,
    stage_edit_on_create,
)
from src.agent.replacements import (
    Ambiguous,
    NoMatch,
    Replacement,
    ReplacementError,
    # Private only by name. It is the engine's own uniqueness count, and the
    # refusal message below has to quote exactly the number the engine refused
    # on -- reimplementing it here is how the message and the check drift apart.
    count_overlapping,
)
from src.agent.tools.base import (
    ToolContext,
    ToolError,
    args_hash,
    record_step,
    result_hash,
)
from src.agent.tools.files import file_content, resolve_entry, staged_create_content
from src.core.config import Settings


@dataclass(frozen=True)
class EditResult:
    """What a review UI needs: the path, which op, and what changed.

    Plain values, per the rule in `list_files`'s docstring. `stage_edit` returns
    an `AgentFileEdit` and `record_step` an `AgentStep`, and both are detached
    and expired once the wrapper commits and closes -- so everything the caller
    needs is read off those rows here, before the commit.
    """

    path: str
    op: str
    preview_lines: int
    replaced: int


def _edit_file(
    session: Session,
    task: AgentTask,
    path: str,
    old_string: str,
    new_string: str,
    replace_all: bool = False,
    *,
    iteration: int = 0,
    settings: Settings,
) -> EditResult:
    """Stage one replacement. Refuses zero or several matches.

    The refusal is the feature: it forces enough surrounding context to be
    unambiguous, which makes the match itself the staleness check -- on content
    rather than on a version number.
    """
    # The create channel first, because a staged create has no `FileEntry` and
    # `resolve_entry` would refuse a path `list_files`, `outline` and `search`
    # all show. Editing one appends to that create's content rather than staging
    # a second row -- (task_id, path) is unique, and `stage_edit` keys on an
    # entry that does not exist.
    staged_create = staged_create_content(session, task, path)
    entry = None if staged_create is not None else resolve_entry(session, task, path)
    # Count against exactly what the stager will apply to. Both stagers chain
    # off the pending row's own text, so counting against the snapshot would put
    # the wrong number in the Ambiguous message -- the one number the model uses
    # to decide whether to add context or pass replace_all.
    current = (staged_create if entry is None
               else file_content(session, task, entry)[0])
    # Overlapping positions, not `str.count`: a self-overlapping needle is not
    # unique, and `str.count` calling it unique is what let `str.replace` edit
    # the leftmost match one line from where the agent aimed.
    occurrences = count_overlapping(current, old_string)

    replacement = Replacement(old_string, new_string, replace_all=replace_all)
    try:
        if entry is None:
            row = stage_edit_on_create(session, task.id, path, replacement,
                                       settings=settings)
        else:
            row = stage_edit(session, task.id, entry, replacement, settings=settings)
    except NoMatch as exc:
        # Name the string: the model's next move is to widen its context, and it
        # cannot do that without knowing what failed to match.
        raise ToolError(
            f"{old_string!r} does not appear in {path!r}. Read the file and use "
            f"text that is present.", retryable=False,
        ) from exc
    except Ambiguous as exc:
        raise ToolError(
            f"{old_string!r} appears {occurrences} times in {path!r}. Include more "
            f"surrounding text to make it unique, or pass replace_all=True.",
            retryable=False,
        ) from exc
    except ReplacementError as exc:
        # The base class, for the cases that are neither NoMatch nor Ambiguous --
        # an empty `old_string` is refused by the engine. Without this it escapes
        # as something Phase 3's graph has no branch for.
        raise ToolError(str(exc), retryable=False) from exc
    except OverlayError as exc:
        raise ToolError(str(exc), retryable=False) from exc

    # What was actually substituted, which is not `occurrences`: `str.replace`
    # works on non-overlapping matches, so `aaa` -> `ba` is one substitution
    # against two starting positions. The review UI reads this number against
    # the content, so it has to be the number of substitutions and not the
    # number of positions.
    replaced = current.count(old_string) if replace_all else 1
    # Read off the row BEFORE the wrapper commits; `row` is expired after that.
    preview_lines = len(row.preview_content.split("\n"))

    # `row.op`, not a literal OP_EDIT: editing a staged create leaves it a
    # create, and telling a review panel "edit" about a file that does not exist
    # in the project yet would send it looking for a diff base there is none of.
    result = EditResult(path=path, op=row.op, preview_lines=preview_lines,
                        replaced=replaced)
    # `old_string` and `new_string` are in the digest but NOT in `tool_input`:
    # the column is read back by a human reviewing the run, and a whole
    # paragraph of replacement text there would drown it. The detector needs
    # the opposite -- without them, two different edits to one path look like
    # the same call repeated.
    args = {"path": path, "replace_all": replace_all,
            "old_string": old_string, "new_string": new_string}
    record_step(session, task, node="tool", iteration=iteration, tool_name="edit_file",
                tool_input={"path": path, "replace_all": replace_all},
                tool_output={"path": path, "replaced": replaced},
                tool_args_sha256=args_hash(args),
                result_sha256=result_hash(result))
    return result


def _write_file(
    session: Session,
    task: AgentTask,
    path: str,
    content: str,
    *,
    iteration: int = 0,
    settings: Settings,
) -> EditResult:
    """Stage a new file. Refuses a path that already exists.

    A whole-document overwrite arriving as a create is the one shape that loses a
    human's work without appearing in a diff, so this refuses and names the tool
    that is correct instead.

    Paths are not re-validated here: `stage_create` already rejects an absolute
    path, a trailing slash, an empty path, traversal on any segment and the
    toolchain-executed names, because the path reaches it straight from the
    model. A second check here would be a second place for "what counts as a
    path" to drift.
    """
    try:
        row = stage_create(session, task.id, task.project_id, path, content,
                           settings=settings)
    except OverlayError as exc:
        message = str(exc)
        if "already exists" in message:
            message = (f"{path!r} already exists. Use edit_file to change it; "
                       f"write_file only creates new files.")
        raise ToolError(message, retryable=False) from exc

    preview_lines = len(row.preview_content.split("\n"))
    result = EditResult(path=path, op=row.op, preview_lines=preview_lines, replaced=0)
    # `content` is in the digest but not in `tool_input`, for the same reason
    # as `edit_file`'s strings: a whole document in a column a human reads
    # would drown it, while leaving it out of the digest makes two writes of
    # different documents indistinguishable to the detector.
    args = {"path": path, "content": content}
    record_step(session, task, node="tool", iteration=iteration, tool_name="write_file",
                tool_input={"path": path},
                tool_output={"path": path, "bytes": len(content.encode("utf-8"))},
                tool_args_sha256=args_hash(args),
                result_sha256=result_hash(result))
    return result


def edit_file(ctx: ToolContext, path: str, old_string: str, new_string: str,
              replace_all: bool = False, *,
              settings: Settings | None = None) -> EditResult:
    """The public tool. Same shape as `list_files`: see its docstring for the rule.

    The commit here is the one that matters: this is the first tool whose
    transaction holds a write, so the staged row and its step row land together
    or not at all, and a refusal anywhere above rolls both back.
    """
    with ctx.session() as session:
        task = session.get(AgentTask, ctx.task_id)
        if task is None:
            raise ToolError("This agent task no longer exists.")
        result = _edit_file(session, task, path, old_string, new_string, replace_all,
                            iteration=ctx.iteration, settings=settings or ctx.settings)
        session.commit()
        return result


def write_file(ctx: ToolContext, path: str, content: str, *,
               settings: Settings | None = None) -> EditResult:
    """The public tool. Same shape as `edit_file`."""
    with ctx.session() as session:
        task = session.get(AgentTask, ctx.task_id)
        if task is None:
            raise ToolError("This agent task no longer exists.")
        result = _write_file(session, task, path, content,
                             iteration=ctx.iteration, settings=settings or ctx.settings)
        session.commit()
        return result
