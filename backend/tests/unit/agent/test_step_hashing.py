"""The canonical digest every step row and every detector is taken over.

Mutation tests for the four `json.dumps` arguments, so each one names the
default it defends. A digest that disagrees across writers makes every repeat
look novel, and the no-progress detector then silently never fires -- nothing
fails, which is the part that makes it expensive.
"""
from src.agent.tools.base import args_hash, canonical_json, result_hash


def test_key_order_does_not_change_the_hash():
    # sort_keys=True. Without it, two writers building the same dict in a
    # different order produce different digests and every repeat looks novel.
    assert args_hash({"a": 1, "b": 2}) == args_hash({"b": 2, "a": 1})


def test_whitespace_does_not_change_the_hash():
    # separators=(",", ":"). json.dumps defaults to ", " and ": ".
    assert canonical_json({"a": 1}) == '{"a":1}'


def test_non_ascii_is_not_escaped():
    # ensure_ascii=False. The default would hash "é" and a UTF-8 writer
    # would hash the byte -- same text, two digests.
    assert canonical_json({"a": "é"}) == '{"a":"é"}'


def test_distinct_arguments_hash_distinctly():
    assert args_hash({"path": "a.tex"}) != args_hash({"path": "b.tex"})


def test_none_hashes_to_none():
    # A step with no tool call must leave the column NULL, not hash "null" --
    # otherwise every plan step shares one digest and the repeat detector
    # counts model turns as repeated tool calls.
    assert args_hash(None) is None
    assert result_hash(None) is None


def test_result_hash_uses_the_same_serialisation_as_result_bytes():
    # Both go through _jsonable, so a Diagnostic's omitted `raw` is omitted
    # from the digest too -- the verbatim log the model never sees must not be
    # able to move it. `severity` is the first required field (log_parser.py:56)
    # and `raw` is field(default="", compare=False), so the two instances are
    # already equal; this pins that as_dict, not __eq__, is what was hashed.
    from src.compiles.log_parser import Diagnostic
    kw = dict(severity="error", message="m", file="a.tex", line=1)
    assert result_hash(Diagnostic(**kw, raw="VERBATIM LOG")) == \
           result_hash(Diagnostic(**kw, raw="DIFFERENT LOG"))
