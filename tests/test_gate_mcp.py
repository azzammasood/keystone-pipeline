"""MCP conformance for `keystone mcp serve` (ADR-095), on the fixture pack.

One session over real stdio (the server as a subprocess, as an agent runs it) checks the
handshake, the tool list and schemas, the read-only annotations, the resources and a tool call
end to end; in-process sessions check every tool and the error path. Also `fetch-pack` against
a mocked GitHub API (no network).
"""

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import Client, StdioServerParameters

from keystone.fetch.client import PoliteClient
from keystone.gate import fetch
from keystone.gate.server import build
from keystone.policy import load_policy

FIX = Path(__file__).parent / "fixtures"
PACK = FIX / "querypack" / "pack"
LOCKS = FIX / "lockfiles"
TOOLS = {
    "package_signals",
    "repo_signals",
    "open_vulns",
    "scan_lockfile",
    "diff_lockfiles",
    "compare",
}


def _check_listing(tools: Any, resources: Any) -> None:
    assert {t.name for t in tools.tools} == TOOLS
    for t in tools.tools:
        assert t.description, t.name
        assert t.input_schema["type"] == "object"
        assert t.annotations is not None and t.annotations.read_only_hint is True
        assert t.annotations.destructive_hint is False
    assert {str(r.uri) for r in resources.resources} == {
        "keystone://semantic",
        "keystone://limitations",
    }


def test_stdio_session_end_to_end() -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from keystone.cli import app; app()", "mcp", "serve", "--pack", str(PACK)],
    )

    async def run() -> None:
        async with Client(params) as c:
            _check_listing(await c.list_tools(), await c.list_resources())
            got = await c.call_tool(
                "package_signals", {"ecosystem": "PyPI", "name": "keystone-fixture-thin"}
            )
            assert not got.is_error
            assert got.structured_content is not None
            row = got.structured_content["rows"]
            assert row["radar"][0]["fragility_percentile"] == 100.0
            text = (await c.read_resource("keystone://limitations")).contents[0]
            assert "limitations" in json.loads(text.text)  # type: ignore[union-attr]

    asyncio.run(run())


def _call(name: str, args: dict[str, Any]) -> Any:
    async def run() -> Any:
        async with Client(build(PACK)) as c:
            return await c.call_tool(name, args)

    return asyncio.run(run())


def test_every_tool_in_process() -> None:
    lock = (LOCKS / "package-lock.json").read_text("utf-8")
    got = _call("scan_lockfile", {"text": lock})
    assert got.structured_content["kind"] == "npm"
    rows = {r["package_key"]: r for r in got.structured_content["rows"]}
    assert rows["npm/@keystone-fixture/mid"]["malicious"] == 1
    assert rows["npm/left-pad"]["in_pack"] is False
    old = "keystone-fixture-steady==2.0.0\n"
    new = "keystone-fixture-steady==2.0.1\nKeystone_Fixture.Thin==1.4.0\n"
    got = _call("diff_lockfiles", {"old": old, "new": new})
    assert [(r["package_key"], r["change"]) for r in got.structured_content["rows"]] == [
        ("PyPI/keystone-fixture-steady", "changed"),
        ("PyPI/keystone-fixture-thin", "added"),
    ]
    got = _call("repo_signals", {"repo": "keystone-fixture/mid"})
    assert got.structured_content["rows"]["radar"][0]["rank"] == 2
    got = _call("open_vulns", {"package": "PyPI/keystone-fixture-thin"})
    assert [v["vuln_id"] for v in got.structured_content["rows"]["open_advisories"]] == [
        "GHSA-fixt-0001"
    ]
    got = _call("compare", {"packages": ["npm/left-pad", "PyPI/keystone-fixture-steady"]})
    assert [r["package_key"] for r in got.structured_content["rows"]] == [
        "npm/left-pad",
        "PyPI/keystone-fixture-steady",
    ]


def test_bad_input_is_a_clean_tool_error() -> None:
    got = _call("open_vulns", {"package": "no-ecosystem"})
    assert got.is_error and "ecosystem/name" in got.content[0].text
    got = _call("scan_lockfile", {"text": "{broken", "kind": "npm"})
    assert got.is_error and "not valid JSON" in got.content[0].text


def test_semantic_notes_come_from_the_metadata() -> None:
    async def run() -> Any:
        async with Client(build(PACK)) as c:
            return await c.read_resource("keystone://semantic")

    doc = json.loads(asyncio.run(run()).contents[0].text)
    terms = {t["term"] for t in doc["glossary"]}
    assert "fragility" in terms
    tables = {t["table"]: t for t in doc["tables"]}
    cols = {c["name"]: c["description"] for c in tables["dim_package"]["columns"]}
    assert cols["ecosystem"]  # from metadata/catalog.json, not written here
    radar = {c["name"]: c["description"] for c in tables["radar"]["columns"]}
    assert "prediction" in radar["note"]


# -- fetch-pack (mocked GitHub API) -------------------------------------------------------------


def _release(pack: Path) -> tuple[dict[str, bytes], dict[str, Any]]:
    files = {"querypack__querypack.json": (pack / "querypack.json").read_bytes()}
    manifest = json.loads(files["querypack__querypack.json"])
    for row in manifest["rows"]:
        files[row["asset"]] = (pack / Path(row["path"]).name).read_bytes()
    assets = [{"name": n, "url": f"https://api.github.com/assets/{n}"} for n in files]
    return files, {"assets": assets}


def _transport(files: dict[str, bytes], release: Any, seen: list[str]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        if url.endswith("/robots.txt"):
            return httpx.Response(404)
        if url.endswith("/releases/tags/site-data"):
            return httpx.Response(200, json=release)
        if "/assets/" in url:
            assert request.headers["accept"] == "application/octet-stream"
            name = url.rsplit("/", 1)[1]
            loc = f"https://release-assets.githubusercontent.com/x/{name}?sig=1"
            return httpx.Response(302, headers={"location": loc})
        if url.startswith("https://release-assets.githubusercontent.com/x/"):
            assert "authorization" not in request.headers  # the token stays with the API
            body = files[url.rsplit("/", 1)[1].split("?", 1)[0]]
            return httpx.Response(
                200, stream=httpx.ByteStream(body), headers={"content-length": str(len(body))}
            )
        return httpx.Response(500)

    return httpx.MockTransport(handler)


def _fetch(out: Path, transport: httpx.MockTransport, token: str | None = "t") -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        policy = load_policy()
        fast = policy.default_limits.model_copy(update={"requests_per_second": 1000.0})
        policy = policy.model_copy(update={"hosts": {}, "default_limits": fast})  # no pacing
        async with PoliteClient(policy, transport, backoff_seconds=0) as c:
            return await fetch.fetch(out, token=token, client=c)

    return asyncio.run(run())


def test_fetch_pack_verifies_and_reuses(tmp_path: Path) -> None:
    files, release = _release(PACK)
    out = tmp_path / "pack"
    seen: list[str] = []
    got = _fetch(out, _transport(files, release, seen))
    assert got["tables"] == 8 and got["reused"] == 0
    for name in files:
        local = out / ("querypack.json" if name == "querypack__querypack.json" else name[11:])
        assert hashlib.sha256(local.read_bytes()).digest() == hashlib.sha256(files[name]).digest()
    assert not any("github.com/azzammasood" in u for u in seen)  # never the robots-disallowed path
    seen.clear()
    got = _fetch(out, _transport(files, release, seen))
    assert got["reused"] == 8  # unchanged tables: no request for them
    assert sum("/assets/" in u for u in seen) == 1  # the manifest only


def test_fetch_pack_refuses_a_mismatch_and_keeps_the_old_pack(tmp_path: Path) -> None:
    files, release = _release(PACK)
    out = tmp_path / "pack"
    _fetch(out, _transport(files, release, []))
    (out / "radar.parquet").write_bytes(b"stale local copy")  # forces a download
    files["querypack__radar.parquet"] = b"tampered"
    with pytest.raises(fetch.FetchError, match="does not match"):
        _fetch(out, _transport(files, release, []))
    assert (out / "radar.parquet").read_bytes() == b"stale local copy"  # out is untouched
    assert not (tmp_path / "pack.staging").exists()


def test_fetch_pack_without_a_pack(tmp_path: Path) -> None:
    with pytest.raises(fetch.NoPack):
        _fetch(tmp_path / "p", _transport({}, {"assets": []}, []))


def test_fetch_pack_refuses_a_directory_that_is_not_a_pack(tmp_path: Path) -> None:
    (tmp_path / "keep.txt").write_text("mine")
    with pytest.raises(fetch.FetchError, match="not a query pack"):
        _fetch(tmp_path, _transport({}, {"assets": []}, []))
    assert (tmp_path / "keep.txt").read_text() == "mine"


def test_recorded_session_runs_every_step_over_stdio() -> None:
    """The F1 evidence recorder (keystone.gate.record) against the fixture pack: a real stdio
    session, every step answered, the bad-input step a clean tool error."""

    from keystone.gate import record

    text = asyncio.run(record.record(PACK))
    assert "## Handshake" in text and "Server `keystone`" in text
    assert text.count("Reply (error: False)") == len(record.STEPS) - 1
    assert text.count("Reply (error: True)") == 1
    for _, tool, _ in record.STEPS:
        assert f"`{tool}`" in text
