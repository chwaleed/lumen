"""Exact, unique string replacement.

This is both the agent's edit primitive and its staleness check, which is why it
lives on its own with no I/O. A replacement whose `old_string` still starts at
exactly one position is unambiguous however the rest of the file changed -- that
single property is what lets accept re-apply an edit to current content instead
of comparing version numbers and giving up on any mismatch.

"One position" counts overlaps, because `str.count` does not and a
self-overlapping needle is not unique; see `_count_overlapping`. The property
holds for a single replacement only. `replace_all` asserts "every occurrence"
instead, so it rewrites whatever is there when accept runs, including matches
that appeared while the run waited for review.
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


def _count_overlapping(content: str, needle: str) -> int:
    """How many positions `needle` starts at, counting overlaps.

    `str.count` counts NON-overlapping occurrences, so it called a
    self-overlapping needle unique: '\\n\\n' in 'x\\n\\n\\ny' counted 1, the
    uniqueness check below passed, and `str.replace` then substituted at the
    leftmost position -- one line above where the agent anchored, silently and
    with no conflict raised. Advancing by one character instead of by the
    needle's length makes that case the two matches it really is.

    An empty needle is refused by the caller before reaching here. It would not
    spin if it did arrive -- `find('')` runs out at len+1 -- but it would report
    a match at every index, which is why it is a caller bug rather than a count.
    """
    found = 0
    index = content.find(needle)
    while index != -1:
        found += 1
        index = content.find(needle, index + 1)
    return found


def apply_replacement(content: str, replacement: Replacement) -> str:
    if not replacement.old_string:
        # str.count("") is len+1 and str.replace("") splices between every
        # character, so an empty needle is not a degenerate case to handle -- it
        # is a caller bug to refuse.
        raise ReplacementError("old_string must not be empty.")

    occurrences = _count_overlapping(content, replacement.old_string)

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
