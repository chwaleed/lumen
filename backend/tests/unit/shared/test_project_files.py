"""Guards on the names that become path components in the compile work dir.

The interesting case is not traversal -- `safe_component` has always caught that
-- but names the toolchain *executes*. latexmk reads `latexmkrc`/`.latexmkrc`
from its working directory and interprets them as Perl, before any option
compile.sh sets and outside the `shell_escape` allowlist of ADR 0009. Measured
on the pinned image, a project-supplied `.latexmkrc` wrote a file inside the
container.
"""
import pytest

from src.shared.project_files import (
    ProjectFilesError,
    is_executed_by_toolchain,
    safe_component,
)


class TestIsExecutedByToolchain:
    @pytest.mark.parametrize(
        "name",
        [
            "latexmkrc",
            ".latexmkrc",
            "texmf.cnf",
            # Case-insensitive: the compiler is case-sensitive here, but a
            # case-insensitive filesystem upstream would fold these together.
            ".LatexmkRC",
            "TEXMF.CNF",
            # Whitespace is stripped before the comparison, so padding a name
            # does not sneak it past.
            "  .latexmkrc  ",
        ],
    )
    def test_rejects_names_the_toolchain_runs(self, name: str) -> None:
        assert is_executed_by_toolchain(name) is True

    @pytest.mark.parametrize(
        "name",
        [
            "main.tex",
            "refs.bib",
            "thesis.cls",
            # Not the rc file: latexmk reads only the two exact names.
            "latexmkrc.tex",
            "my-latexmkrc",
            ".gitignore",
        ],
    )
    def test_allows_ordinary_project_files(self, name: str) -> None:
        assert is_executed_by_toolchain(name) is False


class TestSafeComponent:
    @pytest.mark.parametrize("name", ["main.tex", "chapter 1.tex", ".gitignore"])
    def test_returns_ordinary_names_unchanged(self, name: str) -> None:
        assert safe_component(name) == name

    @pytest.mark.parametrize(
        "name",
        ["", ".", "..", "a/b", "a\\b", "a\x00b"],
    )
    def test_refuses_anything_that_could_escape_the_work_dir(self, name: str) -> None:
        with pytest.raises(ProjectFilesError):
            safe_component(name)

    @pytest.mark.parametrize("name", ["latexmkrc", ".latexmkrc", "texmf.cnf"])
    def test_refuses_names_the_toolchain_executes(self, name: str) -> None:
        # This is the last line of defence rather than the first: compile.sh
        # passes -norc, and file-entry creation rejects the name. It matters
        # because every path into the work directory funnels through here,
        # including archive import.
        with pytest.raises(ProjectFilesError, match="executed by the toolchain"):
            safe_component(name)
