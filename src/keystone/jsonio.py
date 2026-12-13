"""JSON in and out with the standard library, as strict as orjson was (ADR-102).

orjson was dropped: PYSEC-2026-4403 (keys with colliding hashes are assigned to the wrong
field on `loads`, and GH Archive is third-party input) and three more advisories with no fixed
release. `loads` keeps orjson's rejections, so the same lines still go to quarantine:
- NaN, Infinity and -Infinity are not JSON;
- integers must fit in 64 bits (signed minimum to unsigned maximum);
- input must be valid UTF-8, and a lone surrogate escape (`\\ud800` without its pair) is
  rejected, as orjson does.
Every failure is a `json.JSONDecodeError`, the class callers already catch.
`dumps` returns compact UTF-8 bytes, like orjson's default.
"""

import json
import re
from typing import Any

_I64_MIN = -(2**63)
_U64_MAX = 2**64 - 1
_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")


class _Reject(ValueError):
    pass


def _int(text: str) -> int:
    v = int(text)
    if not _I64_MIN <= v <= _U64_MAX:
        raise _Reject(f"integer exceeds 64-bit range: {text[:30]}")
    return v


def _constant(name: str) -> Any:
    raise _Reject(f"{name} is not valid JSON")


def _check_strings(value: Any) -> None:
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            if _LONE_SURROGATE.search(v):
                raise _Reject("lone surrogate in string")
        elif isinstance(v, dict):
            for k, x in v.items():
                if _LONE_SURROGATE.search(k):
                    raise _Reject("lone surrogate in key")
                stack.append(x)
        elif isinstance(v, list):
            stack.extend(v)


def loads(data: bytes | bytearray | str) -> Any:
    try:
        text = data if isinstance(data, str) else bytes(data).decode("utf-8")
        value = json.loads(text, parse_int=_int, parse_constant=_constant)
        if "\\u" in text and re.search(r"\\u[dD][89a-fA-F]", text):
            _check_strings(value)  # only text with a surrogate escape can hold a lone one
    except json.JSONDecodeError:
        raise
    except (_Reject, UnicodeDecodeError, RecursionError) as exc:
        raise json.JSONDecodeError(str(exc), "", 0) from exc
    return value


def dumps(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


JSONDecodeError = json.JSONDecodeError
