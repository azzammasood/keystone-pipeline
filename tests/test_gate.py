"""The dependency gate (ADR-095): lockfile parsers, pack queries, policy and the comment table.

Runs on the committed fixture pack (`tests/fixtures/querypack/`, synthetic `keystone-fixture-*`
names only) and the sample lockfiles in `tests/fixtures/lockfiles/`.
"""

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from keystone.cli import app
from keystone.gate import check, lockfiles
from keystone.gate.pack import Pack, PackError, parse_package

FIX = Path(__file__).parent / "fixtures"
PACK = FIX / "querypack" / "pack"
LOCKS = FIX / "lockfiles"
ROOT = Path(__file__).parents[1]


def _deps(name: str, kind: str | None = None) -> set[tuple[str, str, str | None]]:
    text = (LOCKS / name).read_text("utf-8")
    return {(d.ecosystem, d.name, d.version) for d in lockfiles.parse(text, kind)}


def test_requirements() -> None:
    assert _deps("requirements.txt") == {
        ("PyPI", "Keystone_Fixture.Thin", "1.4.0"),
        ("PyPI", "keystone-fixture-steady", "2.0.1"),
        ("PyPI", "keystone-fixture-unknown", None),  # not pinned: no version invented
    }


def test_poetry_and_uv_skip_local_projects() -> None:
    assert _deps("poetry.lock") == {
        ("PyPI", "keystone-fixture-thin", "1.4.0"),
        ("PyPI", "local-thing", None),
    }
    assert _deps("uv.lock") == {("PyPI", "keystone-fixture-steady", "2.0.1")}


def test_npm_and_pnpm() -> None:
    assert _deps("package-lock.json") == {
        ("npm", "@keystone-fixture/mid", "3.1.0"),
        ("npm", "left-pad", "1.3.0"),
        ("npm", "real-name", "1.0.0"),  # an alias installs the real package
    }
    assert _deps("pnpm-lock.yaml") == {
        ("npm", "@keystone-fixture/mid", "3.1.0"),
        ("npm", "react", "18.2.0"),
    }


def test_pnpm_v5_and_v6_keys() -> None:
    text = (
        "lockfileVersion: 5.4\npackages:\n  /@scope/a/1.0.0:\n    x: 1\n"
        "  /b/2.0.0_c@1.0.0:\n    x: 1\n"
    )
    assert {(d.name, d.version) for d in lockfiles.parse(text)} == {
        ("@scope/a", "1.0.0"),
        ("b", "2.0.0"),
    }
    v6 = "lockfileVersion: '6.0'\npackages:\n  /@scope/a@1.0.0(x@1.0.0):\n    x: 1\n"
    assert [(d.name, d.version) for d in lockfiles.parse(v6)] == [("@scope/a", "1.0.0")]


def test_gosum_skips_go_mod_only_lines() -> None:
    # golang.org/x/text has only a /go.mod hash: its graph was read, its code not used
    assert _deps("go.sum") == {("Go", "github.com/keystone-fixture/steady", "v1.2.0")}


def test_requirements_edge_cases() -> None:
    text = "\ufeffa==1.0\t# tab comment\nb==1.*\nc===2.0\n"
    got = {(d.name, d.version) for d in lockfiles.parse(text, "requirements")}
    assert got == {("a", "1.0"), ("b", None), ("c", "2.0")}


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("requirements.txt", "requirements"),
        ("poetry.lock", "poetry"),
        ("uv.lock", "uv"),
        ("package-lock.json", "npm"),
        ("pnpm-lock.yaml", "pnpm"),
        ("go.sum", "gosum"),
    ],
)
def test_kind_from_name_and_content(name: str, kind: str) -> None:
    assert lockfiles.kind_for(f"sub/dir/{name}") == kind
    assert lockfiles.sniff((LOCKS / name).read_text("utf-8")) == kind


def test_this_repos_uv_lock_parses() -> None:
    deps = lockfiles.parse((ROOT / "uv.lock").read_text("utf-8"), "uv")
    keys = {d.key for d in deps}
    assert "PyPI/duckdb" in keys and "PyPI/mcp" in keys
    assert "PyPI/keystone" not in keys  # the project itself is skipped


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("{not json", "npm"),
        ("[[package]\nname=", "uv"),
        ("not a go.sum line", "gosum"),
        ("lockfileVersion: '9.0'\npackages:\n  nonsense:\n    x: 1\n", "pnpm"),
        ("!!! what", "requirements"),
        ("x", "cargo"),
    ],
)
def test_unparseable_lockfiles_are_refused(text: str, kind: str) -> None:
    with pytest.raises(lockfiles.LockfileError):
        lockfiles.parse(text, kind)


def test_diff_lists_added_and_changed_only() -> None:
    old = lockfiles.parse("a==1.0\nb==1.0\nc==1.0\n")
    new = lockfiles.parse("A==1.0\nb==2.0\nd==0.1\n")  # a renamed case only: unchanged
    got = [(c.key, c.change, c.old, c.new) for c in lockfiles.diff(old, new)]
    assert got == [
        ("PyPI/b", "changed", ("1.0",), ("2.0",)),
        ("PyPI/d", "added", (), ("0.1",)),
    ]


def test_parse_package_forms() -> None:
    assert parse_package("pypi/Keystone_Fixture.Thin") == "PyPI/keystone-fixture-thin"
    assert parse_package("pkg:npm/%40keystone-fixture/mid@3.1.0") == "npm/@keystone-fixture/mid"
    assert parse_package("pkg:golang/github.com/x/y@v1") == "Go/github.com/x/y"
    assert parse_package("NPM:left-pad") == "npm/left-pad"
    assert parse_package("npm:@scope/pkg") == "npm/@scope/pkg"
    assert parse_package("golang/github.com/x/y") == "Go/github.com/x/y"
    with pytest.raises(ValueError):
        parse_package("left-pad")


@pytest.fixture
def pack() -> Pack:
    return Pack(PACK)


def test_package_signals_matches_osv_spelling(pack: Pack) -> None:
    got = pack.package_signals("pypi", "keystone_fixture_thin")
    row = got["rows"]
    assert row["in_pack"] and row["package"][0]["package_key"] == "PyPI/Keystone_Fixture.Thin"
    assert row["advisories"]["critical"] == 1  # the withdrawn HIGH is not open
    radar = row["radar"][0]
    assert (radar["fragility"], radar["fragility_percentile"], radar["rank"]) == (82.0, 100.0, 1)
    assert radar["top_signals"][0]["reason"].startswith("fixture:")
    assert got["as_of"].startswith("2025-11-28")
    assert any("never that a project will be abandoned" in c for c in got["caveats"])
    assert any("spans payload eras E2 to E3" in c for c in got["caveats"])


def test_missing_package_is_not_a_clean_bill(pack: Pack) -> None:
    got = pack.package_signals("npm", "left-pad")
    assert got["rows"]["in_pack"] is False
    assert any("not a clean bill" in c for c in got["caveats"])


def test_repo_signals_by_name_url_and_id(pack: Pack) -> None:
    for ref in ("keystone-fixture/steady", "https://github.com/Keystone-Fixture/Steady.git", "102"):
        row = pack.repo_signals(ref)["rows"]
        assert row["in_pack"] and row["radar"][0]["fragility_percentile"] == 33.3
        assert {p["package_key"] for p in row["packages"]} == {
            "Go/github.com/keystone-fixture/steady",
            "PyPI/keystone-fixture-steady",
        }
    months = pack.repo_signals("keystone-fixture/thin")["rows"]["recent_months"]
    assert {(m["month"], m["era"]) for m in months} >= {("2025-10-01", "E2"), ("2025-10-01", "E3")}


def test_open_vulns_and_compare(pack: Pack) -> None:
    vulns = pack.open_vulns("npm/@keystone-fixture/mid")["rows"]["open_advisories"]
    assert [(v["vuln_id"], v["is_malicious"]) for v in vulns] == [("MAL-fixt-0004", True)]
    rows = pack.compare(["npm/left-pad", "PyPI/keystone-fixture-thin"])["rows"]
    assert [r["package_key"] for r in rows] == ["npm/left-pad", "PyPI/keystone-fixture-thin"]
    with pytest.raises(ValueError):
        pack.compare([f"npm/p{i}" for i in range(21)])


def test_a_tampered_pack_is_refused(tmp_path: Path) -> None:
    copy = tmp_path / "pack"
    shutil.copytree(PACK, copy)
    with (copy / "radar.parquet").open("ab") as fh:
        fh.write(b"x")
    with pytest.raises(PackError, match="does not match"):
        Pack(copy)
    with pytest.raises(PackError, match="no querypack.json"):
        Pack(tmp_path)


def test_policy_findings_and_modes(pack: Pack) -> None:
    pairs = [("requirements.txt", "", (LOCKS / "requirements.txt").read_text("utf-8"))]
    res = check.run(pairs, pack, check.Policy())
    by_key = {r["package_key"]: r for r in res.rows}
    assert by_key["PyPI/keystone-fixture-thin"]["findings"] == [
        "fragility at the 100th percentile (policy: >= 90)",
        "1 critical advisory with no fix listed",
    ]
    assert by_key["PyPI/keystone-fixture-steady"]["findings"] == []
    assert by_key["PyPI/keystone-fixture-unknown"]["in_pack"] is False
    assert res.exit_code == 0  # warn-only by default
    strict = check.Policy.model_validate({"mode": "fail", "ignore": ["PyPI/keystone_fixture_thin"]})
    assert check.run(pairs, pack, strict).exit_code == 0  # the only finding is ignored
    assert check.run(pairs, pack, check.Policy(mode="fail")).exit_code == 1
    with pytest.raises(ValueError):
        check.Policy.model_validate({"warn": {"fragility_percentle": 80}})  # typo refused
    with pytest.raises(ValueError):
        check.Policy.model_validate({"ignore": ["no-ecosystem"]})


def test_markdown_table_escapes_and_says_signals(pack: Pack) -> None:
    pairs = [("package-lock.json", "", (LOCKS / "package-lock.json").read_text("utf-8"))]
    res = check.run(pairs, pack, check.Policy())
    text = check.markdown(res)
    assert text.startswith(check.MARKER)
    assert "| npm/\\@keystone-fixture/mid | added 3.1.0 |" in text
    assert "malicious-package report" in text
    assert "Signals, not predictions" in text
    assert "will be abandoned" not in text.replace("never that a project will be abandoned", "")
    hostile = {"package_key": "x|y<script>", "change": "added", "new": ["@team [a](b)"]}
    res.rows = [{**hostile, "findings": []}]
    out = check.markdown(res)
    assert "x\\|y\\<script\\>" in out and "\\@team \\[a\\]\\(b\\)" in out


def test_cli_check_full_and_base(tmp_path: Path) -> None:
    runner = CliRunner()
    md, js = tmp_path / "out.md", tmp_path / "out.json"
    got = runner.invoke(
        app,
        [
            "mcp",
            "check",
            str(LOCKS / "go.sum"),
            "--full",
            "--pack",
            str(PACK),
            "--policy",
            str(tmp_path / "absent.yml"),
            "--markdown",
            str(md),
            "--json",
            str(js),
        ],
    )
    assert got.exit_code == 0, got.output
    doc = json.loads(js.read_text("utf-8"))
    assert {r["package_key"] for r in doc["rows"]} == {"Go/github.com/keystone-fixture/steady"}
    assert "Pack as of 2025-11-28" in md.read_text("utf-8")
    # no pack at all: the changes are listed without signals, and the note says why
    got = runner.invoke(
        app, ["mcp", "check", str(LOCKS / "uv.lock"), "--full", "--pack", str(tmp_path / "nope")]
    )
    assert got.exit_code == 0 and "No query pack available" in got.output
    got = runner.invoke(app, ["mcp", "check", str(LOCKS / "uv.lock")])
    assert got.exit_code != 0  # neither --base nor --full
    got = runner.invoke(app, ["mcp", "check", str(LOCKS / "uv.lock"), "--base", "no-such-ref"])
    assert got.exit_code != 0  # a base that is not here is an error, never "all added"


def test_check_against_a_git_base() -> None:
    runner = CliRunner()
    got = runner.invoke(app, ["mcp", "check", "uv.lock", "--base", "HEAD", "--pack", str(PACK)])
    assert got.exit_code == 0, got.output
    assert "0 added or changed dependencies in uv.lock" in got.output  # HEAD vs itself
