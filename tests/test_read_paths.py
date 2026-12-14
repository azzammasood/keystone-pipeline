"""The list of GH Archive paths the parser reads (F6, ADR-100) matches what the parser reads.

Every fixture hour, plus records that reach the branches the fixtures miss, goes through
`parse_file` with each record wrapped in a dict that notes every key looked up. A path read
but not listed fails (the list would let triage treat a read field as additive); a listed path
never read fails too (the list has gone stale).
"""

import ast
from pathlib import Path
from typing import Any

import pytest
from conftest import FIXTURES, DataDir, record_for, write_gz

from keystone import jsonio
from keystone.parsers import gharchive
from keystone.parsers.drift import MAX_DEPTH
from keystone.parsers.read_paths import READ_AT_DEPTH, READ_PATHS, at_depth, is_read


class Tracked(dict[str, Any]):
    """A dict that records the dotted path of every key looked up through it."""

    def __init__(self, data: dict[str, Any], prefix: str, seen: set[str]) -> None:
        super().__init__(data)
        self._prefix = prefix
        self._seen = seen

    def _path(self, key: str) -> str:
        return f"{self._prefix}.{key}" if self._prefix else key

    def _wrap(self, key: str, value: Any) -> Any:
        if isinstance(value, dict) and not isinstance(value, Tracked):
            return Tracked(value, self._path(key), self._seen)
        return value

    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        self._seen.add(self._path(key))
        return self._wrap(key, super().get(key, default))

    def __getitem__(self, key: str) -> Any:
        self._seen.add(self._path(key))
        return self._wrap(key, super().__getitem__(key))

    def __contains__(self, key: object) -> bool:
        self._seen.add(self._path(str(key)))
        return super().__contains__(key)


# Records for branches the fixture hours do not reach (shapes only; values are made up).
EXTRA: dict[str, list[dict[str, Any]]] = {
    "2012-06-15-12": [  # E1: no `actor` string, so the login comes from actor_attributes
        {
            "type": "IssueCommentEvent",
            "created_at": "2012-06-15T05:00:00-07:00",
            "url": "u",
            "actor_attributes": {"login": "a"},
            "repository": {"owner": "o", "name": "n", "id": 1},
            "payload": {"comment_id": 5, "issue_id": 6},
            "public": True,
        },
        {  # E1 with only `url` marking the Timeline shape, and an issue as a dict
            "type": "IssuesEvent",
            "created_at": "2012-06-15T05:00:00-07:00",
            "url": "u",
            "actor": "a",
            "payload": {"action": "opened", "issue": {"id": 7, "user": {"login": "b"}}},
        },
    ],
}


def _trace(paths: list[tuple[Path, str]], data_dir: DataDir, mp: pytest.MonkeyPatch) -> set[str]:
    seen: set[str] = set()
    load = gharchive._load
    mp.setattr(gharchive, "_load", lambda line: Tracked(load(line), "", seen))
    for path, name in paths:
        ctx = data_dir.sink.context(record_for(path, name))
        result = gharchive.parse_file(path, ctx, data_dir.sink.hasher, None, aliases=())
        assert not result.quarantine, name
    return seen


@pytest.fixture
def traced(data_dir: DataDir, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> set[str]:
    hours = [(p, p.name.removesuffix(".json.gz")) for p in sorted(FIXTURES.glob("*.json.gz"))]
    for name, recs in EXTRA.items():
        hours.append(
            (write_gz(tmp_path / f"{name}.json.gz", [jsonio.dumps(r) for r in recs]), name)
        )
    return _trace(hours, data_dir, monkeypatch)


def test_every_path_the_parser_reads_is_listed(traced: set[str]) -> None:
    assert traced - READ_PATHS == set(), "parser reads paths missing from read_paths.py"


def test_every_listed_path_is_read(traced: set[str]) -> None:
    assert READ_PATHS - traced == set(), "read_paths.py lists paths the parser never reads"


def test_parser_key_literals_are_listed() -> None:
    """A static cross-check: every string key the parser looks up (`.get("k")`, `"k" in x`,
    `x["k"]`) ends some listed path, so a new lookup in an untested branch still fails here."""
    tree = ast.parse(Path(gharchive.__file__).read_text("utf-8"))
    keys: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            keys.add(node.args[0].value)
        elif isinstance(node, ast.Compare) and isinstance(node.left, ast.Constant):
            if isinstance(node.left.value, str) and any(
                isinstance(op, ast.In | ast.NotIn) for op in node.ops
            ):
                keys.add(node.left.value)
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
            and isinstance(node.value, ast.Name)
            and node.value.id == "rec"
        ):
            keys.add(node.slice.value)
    # `person()` builds {"login": ...}; "type" etc. are envelope keys.
    leaves = {p.rsplit(".", 1)[-1] for p in READ_PATHS}
    assert keys - leaves == set()


def test_registry_depth_view() -> None:
    assert at_depth("payload.pull_request.user.id") == "payload.pull_request.user"
    assert all(len(p.split(".")) <= MAX_DEPTH for p in READ_AT_DEPTH)
    assert is_read("payload.pull_request.user")
    assert is_read("payload.pull_request")
    assert not is_read("payload.pull_request.title")
    assert not is_read("payload.commits[]")
