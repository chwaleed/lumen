"""The one piece of this phase with interesting logic and no I/O.

Exact-and-unique string replacement is both the edit primitive and the staleness
check: a replacement that still matches uniquely is unambiguous however the rest
of the file moved. That property is what lets accept re-apply instead of
comparing version numbers, so these tests are the foundation of the conflict
policy rather than a utility's unit tests.
"""
import pytest

from src.agent.replacements import (
    Ambiguous,
    NoMatch,
    Replacement,
    ReplacementError,
    apply_replacement,
    apply_replacements,
    from_dicts,
    to_dicts,
)


class TestApplyReplacement:
    def test_replaces_a_unique_match(self) -> None:
        result = apply_replacement("Hello world", Replacement("Hello", "Goodbye"))
        assert result == "Goodbye world"

    def test_preserves_everything_around_the_match(self) -> None:
        content = "line one\nline two\nline three\n"
        result = apply_replacement(content, Replacement("two", "TWO"))
        assert result == "line one\nline TWO\nline three\n"

    def test_refuses_when_there_is_no_match(self) -> None:
        with pytest.raises(NoMatch) as excinfo:
            apply_replacement("Hello world", Replacement("Nothing", "x"))
        # The message has to name the string, or the agent cannot act on it.
        assert "Nothing" in str(excinfo.value)

    def test_refuses_an_ambiguous_match(self) -> None:
        with pytest.raises(Ambiguous) as excinfo:
            apply_replacement("a b a", Replacement("a", "c"))
        assert "2" in str(excinfo.value)

    def test_an_overlapping_needle_is_ambiguous(self) -> None:
        """str.count is non-overlapping, so it called this needle unique.

        '\\n\\n' in 'x\\n\\n\\ny' is two matches that share a character. Counting
        non-overlapping gave 1, the uniqueness check passed, and str.replace
        then took the LEFTMOST -- editing one line above where the agent
        anchored, with no conflict raised. Two is the honest answer: refuse, and
        make the caller supply more context.
        """
        with pytest.raises(Ambiguous) as excinfo:
            apply_replacement("x\n\n\ny", Replacement("\n\n", "\n\n\\medskip\n"))
        assert "2" in str(excinfo.value)

    def test_a_needle_overlapping_itself_three_deep_counts_every_position(self) -> None:
        with pytest.raises(Ambiguous) as excinfo:
            apply_replacement("aaaa", Replacement("aa", "b"))
        # Positions 0, 1 and 2 -- not the 2 that advancing by the needle's
        # length would find.
        assert "3" in str(excinfo.value)

    def test_replace_all_makes_a_repeated_match_explicit(self) -> None:
        result = apply_replacement("a b a", Replacement("a", "c", replace_all=True))
        assert result == "c b c"

    def test_refuses_an_empty_old_string(self) -> None:
        # str.count("") returns len+1, so an empty needle would look like a
        # thousand matches and replace() would splice between every character.
        with pytest.raises(ReplacementError):
            apply_replacement("anything", Replacement("", "x"))

    def test_a_replacement_that_deletes_is_allowed(self) -> None:
        assert apply_replacement("keep DROP keep", Replacement(" DROP", "")) == "keep keep"

    def test_newlines_and_indentation_are_matched_literally(self) -> None:
        content = "\\begin{itemize}\n  \\item one\n\\end{itemize}"
        result = apply_replacement(content, Replacement("  \\item one", "  \\item two"))
        assert "\\item two" in result

    def test_a_match_that_is_the_whole_content_works(self) -> None:
        assert apply_replacement("all", Replacement("all", "none")) == "none"


class TestApplyReplacements:
    def test_applies_in_order(self) -> None:
        # The second is written against the result of the first, which is the
        # order the agent produced them in.
        result = apply_replacements(
            "one",
            [Replacement("one", "two"), Replacement("two", "three")],
        )
        assert result == "three"

    def test_an_empty_list_returns_the_content_unchanged(self) -> None:
        assert apply_replacements("same", []) == "same"

    def test_the_first_failure_stops_everything(self) -> None:
        # Partial application would leave content nobody authored.
        with pytest.raises(NoMatch):
            apply_replacements(
                "one",
                [Replacement("one", "two"), Replacement("absent", "x")],
            )

    def test_a_later_replacement_can_depend_on_an_earlier_one(self) -> None:
        result = apply_replacements(
            "\\section{Old}\nOld body.",
            [
                Replacement("\\section{Old}", "\\section{New}"),
                Replacement("Old body.", "New body."),
            ],
        )
        assert result == "\\section{New}\nNew body."


class TestJsonRoundTrip:
    def test_round_trips_through_the_json_column_shape(self) -> None:
        originals = [Replacement("a", "b"), Replacement("c", "d", replace_all=True)]
        assert from_dicts(to_dicts(originals)) == originals

    def test_replace_all_defaults_to_false_when_absent(self) -> None:
        assert from_dicts([{"old_string": "a", "new_string": "b"}]) == [
            Replacement("a", "b", replace_all=False)
        ]

    def test_a_malformed_entry_is_refused(self) -> None:
        with pytest.raises(ReplacementError):
            from_dicts([{"old_string": "a"}])
