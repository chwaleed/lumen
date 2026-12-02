"""`service.step_summary`: the one line a tool row reads as.

The expected strings here are derived from what the recorders in
`src/agent/tools/` actually write, so each case doubles as a check that the key
names have not moved under the derivation. A tool whose `tool_output` shape
changes breaks a case here rather than quietly reverting the panel to blank
rows, which is the failure this whole field exists to fix.
"""
from __future__ import annotations

import pytest

from src.agent.service import step_summary


@pytest.mark.parametrize(
    "tool_name,tool_output,expected",
    [
        # outline.py
        ("outline", {"headings": 1, "result_bytes": 74}, "1 heading"),
        ("outline", {"headings": 0, "result_bytes": 2}, "0 headings"),
        ("outline", {"headings": 12, "result_bytes": 900}, "12 headings"),
        # files.py
        ("list_files", {"files": 1, "result_bytes": 30}, "1 file"),
        ("list_files", {"files": 4, "result_bytes": 120}, "4 files"),
        (
            "read_file",
            {"path": "main.tex", "version": 1, "content_sha256": "ab" * 32,
             "result_bytes": 410},
            "main.tex",
        ),
        # writes.py
        ("edit_file", {"path": "main.tex", "replaced": 1},
         "main.tex · 1 replacement"),
        ("edit_file", {"path": "ch/one.tex", "replaced": 3},
         "ch/one.tex · 3 replacements"),
        ("write_file", {"path": "new.tex", "bytes": 1},
         "new.tex · 1 byte"),
        ("write_file", {"path": "new.tex", "bytes": 512},
         "new.tex · 512 bytes"),
        # search.py
        ("search", {"hits": 2, "capped": False, "scope_matched": ["main.tex"],
                    "result_bytes": 80}, "2 hits"),
        ("search", {"hits": 50, "capped": True, "scope_matched": [],
                    "result_bytes": 2000}, "50 hits · capped"),
        # locate.py
        ("locate", {"positions": 1, "stale": False, "reason": None,
                    "result_bytes": 40}, "1 position"),
        ("locate", {"positions": 0, "stale": True, "reason": "No compile yet.",
                    "result_bytes": 60}, "0 positions · stale"),
        # compiling.py
        ("compile", {"job_id": 7, "status": "success", "error_count": 0,
                     "duration_ms": 3100, "diagnostic_sha256": None},
         "success · 0 errors"),
        ("compile", {"job_id": 8, "status": "failed", "error_count": 1,
                     "duration_ms": 900, "diagnostic_sha256": "cd" * 32},
         "failed · 1 error"),
        ("read_log", {"job_id": 8, "diagnostics": 3, "result_bytes": 300},
         "3 diagnostics"),
        ("read_log", {"job_id": 8, "diagnostics": 1, "result_bytes": 90},
         "1 diagnostic"),
    ],
)
def test_each_recording_tool_reads_as_one_line(
    tool_name: str, tool_output: dict, expected: str
) -> None:
    assert step_summary(tool_name, tool_output) == expected


class TestFallsBackToNone:
    """Never a dump of the payload. A blank row is better than an unreadable
    one, and the detail route is where the JSON belongs."""

    def test_a_non_tool_row_has_no_summary(self) -> None:
        """`plan`, `observe` and `finalise` rows carry `message` instead."""
        assert step_summary(None, None) is None

    def test_a_tool_with_no_rule_is_none(self) -> None:
        payload = {"something": "new", "verbose": "x" * 500}
        assert step_summary("some_future_tool", payload) is None

    def test_a_pruned_payload_is_none(self) -> None:
        """The sweep nulls `tool_output` and keeps the row -- §7.1."""
        assert step_summary("read_file", None) is None

    def test_an_empty_payload_is_none(self) -> None:
        assert step_summary("outline", {}) is None

    def test_a_moved_key_does_not_raise(self) -> None:
        """One renamed key must not 500 the panel's poll."""
        assert step_summary("outline", {"heading_count": 3}) is None

    def test_a_payload_that_is_not_a_mapping_does_not_raise(self) -> None:
        """`tool_output` is a JSON column, so a list is physically possible."""
        assert step_summary("outline", [1, 2, 3]) is None
