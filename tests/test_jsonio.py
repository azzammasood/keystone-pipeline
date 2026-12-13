"""Standard-library JSON as strict as orjson was (ADR-102)."""

import json

import pytest

from keystone import jsonio


@pytest.mark.parametrize(
    "bad",
    [
        b"{not json",
        b'{"a": NaN}',
        b'{"a": Infinity}',
        b'{"a": -Infinity}',
        b'{"a": 18446744073709551616}',  # 2**64
        b'{"a": -9223372036854775809}',  # below int64
        b'{"a": "\\ud800"}',  # lone surrogate
        b'{"\\udfff": 1}',
        b'{"a": "\xff"}',  # invalid UTF-8
    ],
)
def test_rejections_match_orjson(bad: bytes) -> None:
    with pytest.raises(json.JSONDecodeError):
        jsonio.loads(bad)


def test_accepts_valid_json_and_dumps_compact_utf8() -> None:
    doc = {"a": 18446744073709551615, "b": -9223372036854775808, "c": "😀 é", "d": [1.5]}
    assert jsonio.loads(jsonio.dumps(doc)) == doc
    assert jsonio.loads('{"e": "\\ud83d\\ude00"}') == {"e": "\U0001f600"}  # a valid pair
    assert jsonio.dumps({"x": [1, "é"]}) == '{"x":[1,"é"]}'.encode()
