import json

import pytest
from pydantic import BaseModel, ConfigDict

from acki_kg.jsonparse import ParseError, parse_json_model


class M(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ok: bool
    note: str


GOOD = {"ok": True, "note": "fine"}


def test_bare_json():
    assert parse_json_model(json.dumps(GOOD), M) == M(**GOOD)


def test_fenced_json():
    assert parse_json_model("```json\n" + json.dumps(GOOD) + "\n```", M).ok is True
    assert parse_json_model("```\n" + json.dumps(GOOD) + "\n```", M).ok is True


def test_fence_with_inner_fence():
    inner = {"ok": True, "note": "see ```code``` and ```json {x}``` here"}
    got = parse_json_model("```json\n" + json.dumps(inner) + "\n```", M)
    assert got.note == inner["note"]


def test_bare_json_with_fence_inside_string():
    inner = {"ok": False, "note": "a ``` b"}
    assert parse_json_model(json.dumps(inner), M).note == "a ``` b"


def test_prose_wrapped_json():
    assert parse_json_model("Here you go:\n" + json.dumps(GOOD) + "\nHope that helps", M).note == "fine"


@pytest.mark.parametrize("raw", ["", "   ", "not json", "{", "}{", "[1, 2]", "```json\nnope\n```", "null"])
def test_garbage_raises_parse_error(raw):
    with pytest.raises(ParseError):
        parse_json_model(raw, M)


def test_extra_key_rejected():
    with pytest.raises(ParseError):
        parse_json_model(json.dumps({**GOOD, "status": "validated"}), M)


@pytest.mark.parametrize("bad", [{"ok": "yes", "note": "x"}, {"ok": 1, "note": "x"}, {"ok": True, "note": 3},
                                 {"ok": True}])
def test_wrong_type_or_missing_key_rejected(bad):
    with pytest.raises(ParseError):
        parse_json_model(json.dumps(bad), M)


def test_parse_error_is_value_error():
    assert issubclass(ParseError, ValueError)
