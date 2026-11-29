"""Exact, unique string replacement.

This is both the agent's edit primitive and its staleness check, which is why it
lives on its own with no I/O. A replacement whose `old_string` still appears
exactly once is unambiguous however the rest of the file changed -- that single
property is what lets accept re-apply an edit to current content instead of
comparing version numbers and giving up on any mismatch.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


class ReplacementError(Exception):
    """A replacement cannot be applied to this content."""


class NoMatch(ReplacementError):
    """`old_string` does not appear. Something changed that region."""


class Ambiguous(ReplacementError):
    """`old_string` appears more than once and `replace_all` was not set."""


@dataclass(frozen=True)
class Replacement:
    old_string: str
    new_string: str
    replace_all: bool = False


def apply_replacement(content: str, replacement: Replacement) -> str:
    if not replacement.old_string:
        # str.count("") is len+1 and str.replace("") splices between every
        # character, so an empty needle is not a degenerate case to handle -- it
        # is a caller bug to refuse.
        raise ReplacementError("old_string must not be empty.")

    occurrences = content.count(replacement.old_string)

    if occurrences == 0:
        raise NoMatch(f"{replacement.old_string!r} does not appear in the file.")

    if occurrences > 1 and not replacement.replace_all:
        raise Ambiguous(
            f"{replacement.old_string!r} appears {occurrences} times. "
            "Include more surrounding context, or set replace_all."
        )

    count = -1 if replacement.replace_all else 1
    return content.replace(replacement.old_string, replacement.new_string, count)


def apply_replacements(content: str, replacements: Sequence[Replacement]) -> str:
    """Apply in order, stopping at the first failure.

    Each replacement is written against the result of the one before it, so
    order matters and a partial application would leave content nobody authored.
    """
    result = content
    for replacement in replacements:
        result = apply_replacement(result, replacement)
    return result


def to_dicts(replacements: Sequence[Replacement]) -> list[dict]:
    return [
        {
            "old_string": r.old_string,
            "new_string": r.new_string,
            "replace_all": r.replace_all,
        }
        for r in replacements
    ]


def from_dicts(raw: Sequence[dict]) -> list[Replacement]:
    replacements: list[Replacement] = []
    for entry in raw:
        if "old_string" not in entry or "new_string" not in entry:
            raise ReplacementError(
                f"A replacement needs old_string and new_string; got {sorted(entry)}."
            )
        replacements.append(
            Replacement(
                old_string=entry["old_string"],
                new_string=entry["new_string"],
                replace_all=bool(entry.get("replace_all", False)),
            )
        )
    return replacements
