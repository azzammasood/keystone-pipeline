"""Drift triage (F6, ADR-100): aliases, findings, code's decisions, gate, era breaks, branch."""

import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import FIXTURES, DataDir, record_for

from keystone.llm import config as llm_config
from keystone.llm.chain import Chain, WouldCost
from keystone.parsers import chaos, triage
from keystone.parsers.aliases import Alias, apply_aliases, load_aliases, save_aliases
from keystone.parsers.drift import load_registry
from keystone.parsers.gharchive import parse_file
from keystone.parsers.mutate import Mutation, mutate_file
from keystone.parsers.triage import HourInput

E3 = "2026-10-19-12"
E2 = "2015-01-01-12"


def _hour(data_dir: DataDir, name: str, path: Path | None = None) -> HourInput:
    src = FIXTURES / f"{name}.json.gz"
    return HourInput(name, path or src, data_dir.sink.context(record_for(src, name)))


def _fixtures(data_dir: DataDir, skip: str = "") -> list[HourInput]:
    names = sorted(p.name.removesuffix(".json.gz") for p in FIXTURES.glob("*.json.gz"))
    return [_hour(data_dir, n) for n in names if n != skip]


def _run(
    data_dir: DataDir, tmp_path: Path, name: str, steps: list[list[Mutation]]
) -> list[HourInput]:
    clean = _hour(data_dir, name)
    out, acc = [clean], []
    day, _, h = name.rpartition("-")
    for i, step in enumerate(steps, start=1):
        acc += step
        later = f"{day}-{int(h) + i}"
        path = mutate_file(clean.path, tmp_path / f"{later}.json.gz", acc)
        out.append(HourInput(later, path, clean.ctx))
    return out


def _labels(answer: dict[str, dict[str, str]]) -> triage.Classifier:
    """A mock model: labels by path ({path: {class, pair}}); anything else additive."""

    def classify(facts: dict[str, Any]) -> dict[str, Any]:
        items = []
        for f in facts["findings"]:
            assert set(f) == {"id", "kind", "scope", "path", "json_types", "read_by_parser"}
            got = answer.get(f["path"], {"class": "additive_unread", "pair": ""})
            items.append({"id": f["id"], "reason": "", **got})
        return {"findings": items, "era_map_entry": "", "metric_note": ""}

    return classify


def test_alias_config_is_empty_and_parser_output_unchanged(data_dir: DataDir) -> None:
    assert load_aliases() == ()
    for h in _fixtures(data_dir):
        a = parse_file(h.path, h.ctx, data_dir.sink.hasher, data_dir.sink.registry)
        b = parse_file(h.path, h.ctx, data_dir.sink.hasher, data_dir.sink.registry, ())
        assert a.events == b.events and a.quarantine == b.quarantine and not a.drift


def test_alias_fills_only_absent_keys(tmp_path: Path) -> None:
    al = Alias(era="E3", scope="IssuesEvent", read="payload.issue.number", source="payload.n")
    rec = {"type": "IssuesEvent", "payload": {"n": 5, "issue": {}}}
    got = apply_aliases(rec, [al], "E3")
    assert got["payload"]["issue"]["number"] == 5 and "number" not in rec["payload"]["issue"]
    kept = {"type": "IssuesEvent", "payload": {"n": 5, "issue": {"number": 1}}}
    assert apply_aliases(kept, [al], "E3") is kept
    assert apply_aliases(rec, [al], "E2") is rec
    e0 = {"type": "IssuesEvent", "payload": {"n": 5, "issue": 9}}  # never replace a non-dict
    assert apply_aliases(e0, [al], "E3")["payload"]["issue"] == 9
    with pytest.raises(ValueError, match="reads"):
        Alias(era="E3", scope="_envelope", read="payload.title", source="x")
    save_aliases([al], tmp_path / "a.yml")
    assert load_aliases(tmp_path / "a.yml") == (al,)


def test_rename_is_recovered_through_the_gate(data_dir: DataDir, tmp_path: Path) -> None:
    run = _run(
        data_dir, tmp_path, E3, [[Mutation("rename", "PushEvent", "payload.head", "payload.h2")]]
    )
    report = triage.triage(
        run,
        _fixtures(data_dir, E3),
        load_registry(),
        data_dir.sink.hasher,
        classifier=_labels({"payload.head": {"class": "rename", "pair": "payload.h2"}}),
        classifier_name="mock",
        min_events=1,
    )
    kinds = {(f.kind, f.path) for f in report.findings}
    assert kinds == {("missing_read", "payload.head"), ("unknown_field", "payload.h2")}
    assert [(a.read, a.source) for a in report.accepted] == [("payload.head", "payload.h2")]
    gate = report.aliases[0].gate
    assert gate is not None and gate.accepted and gate.hours_checked == 8
    assert report.needs_review and not report.by_action("learn")
    parse = triage.parser(data_dir.sink.hasher, load_registry())
    assert parse(run[1], report.accepted).events == parse(run[0], ()).events


def test_gate_rejects_wrong_pairs_and_types(data_dir: DataDir, tmp_path: Path) -> None:
    steps = [[Mutation("rename", "IssuesEvent", "payload.issue.number", "payload.issue.num")]]
    run = _run(data_dir, tmp_path, E3, steps)
    # decoy pair: not a new path of this type, so no candidate and the read path is a removal
    report = triage.triage(
        run,
        [],
        load_registry(),
        data_dir.sink.hasher,
        classifier=_labels({"payload.issue.number": {"class": "rename", "pair": "payload.x"}}),
        classifier_name="mock",
        min_events=1,
    )
    assert report.aliases == []
    assert [f.path for f in report.by_action("era_break")] == ["payload.issue.number"]
    # a same-scope alias of the wrong type quarantines lines: the gate rejects it
    parse = triage.parser(data_dir.sink.hasher, load_registry())
    shapes = {h.name: triage.shape_of(h.name, h.ctx.era, parse(h, ())) for h in run}
    bad = Alias(era="E3", scope="IssuesEvent", read="payload.issue.number", source="payload.action")
    res = triage.gate(bad, (), run, shapes, parse)
    assert not res.accepted and "quarantines" in res.reason  # a str where an int was read


def test_unread_addition_is_learned_but_held_next_to_a_missing_read(
    data_dir: DataDir, tmp_path: Path
) -> None:
    add = Mutation("add", "IssuesEvent", "payload.issue.new_flag")
    run = _run(data_dir, tmp_path, E3, [[add]])
    reg = load_registry()
    report = triage.triage(
        run, [], reg, data_dir.sink.hasher, classifier=None, classifier_name="none", min_events=1
    )
    assert [f.path for f in report.by_action("learn")] == ["payload.issue.new_flag"]
    assert not report.needs_review
    assert triage.learn(report, reg) == 1
    assert reg["E3"]["IssuesEvent"]["payload.issue.new_flag"] == ["str"]
    rm = Mutation("remove", "IssuesEvent", "payload.action")
    run2 = _run(data_dir, tmp_path / "b", E3, [[add, rm]])
    report2 = triage.triage(
        run2, [], load_registry(), data_dir.sink.hasher, classifier=None,
        classifier_name="none", min_events=1,
    )  # fmt: skip
    assert report2.by_action("learn") == []
    assert {f.path for f in report2.by_action("review")} == {"payload.issue.new_flag"}


def test_era_break_needs_one_start_hour(data_dir: DataDir, tmp_path: Path) -> None:
    a = Mutation("remove", "IssuesEvent", "payload.action")
    b = Mutation("remove", "PullRequestEvent", "payload.action")
    reg = load_registry()
    together = _run(data_dir, tmp_path / "t", E3, [[a, b], []])
    rep = triage.triage(
        together, [], reg, data_dir.sink.hasher, classifier=None, classifier_name="none",
        min_events=1,
    )  # fmt: skip
    (brk,) = rep.era_breaks
    assert brk.confirmed and brk.start == "2026-10-19-13"
    assert "action" in brk.columns and brk.draft.startswith("Suspected era break in E3")
    staggered = _run(data_dir, tmp_path / "s", E3, [[a], [b]])
    rep2 = triage.triage(
        staggered, [], reg, data_dir.sink.hasher, classifier=None, classifier_name="none",
        min_events=1,
    )  # fmt: skip
    (brk2,) = rep2.era_breaks
    assert not brk2.confirmed and "different hours" in brk2.reason
    alone = _run(data_dir, tmp_path / "o", E3, [[a, b]])  # nothing after the start hour
    rep3 = triage.triage(
        alone, [], reg, data_dir.sink.hasher, classifier=None, classifier_name="none",
        min_events=1,
    )  # fmt: skip
    assert not rep3.era_breaks[0].confirmed and "no hour after" in rep3.era_breaks[0].reason


def test_array_pair_is_a_note_not_a_crash(data_dir: DataDir, tmp_path: Path) -> None:
    steps = [[Mutation("rename", "PushEvent", "payload.head", "payload.h2")]]
    run = _run(data_dir, tmp_path, E3, steps)
    report = triage.triage(
        run, [], load_registry(), data_dir.sink.hasher,
        classifier=_labels({"payload.head": {"class": "rename", "pair": "payload.h2[]"}}),
        classifier_name="mock", min_events=1,
    )  # fmt: skip
    assert report.aliases == [] and report.by_action("era_break")


def test_clean_hours_give_no_findings(data_dir: DataDir) -> None:
    for h in _fixtures(data_dir):
        twin = HourInput(f"{h.name[:-2]}-{int(h.name.rpartition('-')[2]) + 1}", h.path, h.ctx)
        rep = triage.triage(
            [h, twin], [], load_registry(), data_dir.sink.hasher, classifier=None,
            classifier_name="none", min_events=1,
        )  # fmt: skip
        assert rep.findings == [], h.name


def test_model_text_is_checked_and_values_never_sent(tmp_path: Path) -> None:
    b = triage.EraBreak("E3", "2026-10-19-13", True, "", [{"scope": "IssuesEvent", "path": "p"}])
    facts = {"era": "E3", "start": b.start, "fields": b.fields, "columns": []}
    assert triage._checked("Key path p is absent from 2026-10-19-13.", facts)
    assert triage._checked("This will likely break metrics.", facts) == ""
    assert triage._checked("Absent in 7 hours.", facts) == ""


def _cfg() -> llm_config.LlmConfig:
    raw = llm_config.load().model_dump()
    raw["chain"] = [{"provider": "groq", "model": "g1"}]
    return llm_config.LlmConfig.model_validate(raw)


def test_chain_classifier_uses_the_feature_and_stops_on_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert llm_config.load().feature(triage.FEATURE).enabled
    sent: list[dict[str, Any]] = []
    answer = {"findings": [], "era_map_entry": "", "metric_note": ""}

    def handle(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(answer)}}], "usage": {}},
        )

    def make(feature: str, root: Path) -> Chain:
        return Chain(
            feature, root, cfg=_cfg(), env={"GROQ_API_KEY": "k"},
            http=httpx.Client(transport=httpx.MockTransport(handle)),
            interval=lambda host: 0.0,
        )  # fmt: skip

    monkeypatch.setattr("keystone.llm.chain.Chain", make)
    classify = triage.chain_classifier(tmp_path)
    assert classify({"findings": [{"id": "f1", "path": "payload.x"}]}) == answer
    body = sent[0]
    assert body["response_format"]["type"] == "json_schema"
    assert "payload.x" in body["messages"][1]["content"]

    def costly(facts: dict[str, Any]) -> dict[str, Any]:
        raise WouldCost("402")

    with pytest.raises(WouldCost):
        triage.triage(
            [_hour_plain(), _hour_plain("2026-10-19-13")], [], {}, _hasher(),
            classifier=costly, classifier_name="x", min_events=1,
        )  # fmt: skip


def _hasher() -> Any:
    from conftest import TEST_SALT

    from keystone.parsers.privacy import ActorHasher

    return ActorHasher(TEST_SALT.encode())


def _hour_plain(name: str = E3) -> HourInput:
    from keystone.parsers.parquet import GhArchiveSink
    from keystone.sources import load_sources

    src = FIXTURES / f"{E3}.json.gz"
    sink = GhArchiveSink(load_sources().gharchive, Path(), Path(), Path(), _hasher(), None)
    return HourInput(name, src, sink.context(record_for(src, E3)))


def test_branch_holds_the_reviewed_change(data_dir: DataDir, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    (repo / "README").write_text("x", "utf-8")
    git("add", ".")
    git("commit", "-qm", "init")
    steps = [[Mutation("rename", "PushEvent", "payload.head", "payload.h2")]]
    run = _run(data_dir, tmp_path, E3, steps)
    report = triage.triage(
        run, [], load_registry(), data_dir.sink.hasher,
        classifier=_labels({"payload.head": {"class": "rename", "pair": "payload.h2"}}),
        classifier_name="mock", min_events=1,
    )  # fmt: skip
    kw: dict[str, Any] = {
        "registry": load_registry(),
        "registry_path": repo / "reg.yml",
        "aliases": (),
        "aliases_path": repo / "aliases.yml",
        "stamp": "s",
    }
    with pytest.raises(triage.BranchRefused):
        triage.branch(report, repo, "main", **kw)
    triage.branch(report, repo, "drift/x", **kw)
    assert git("rev-parse", "--abbrev-ref", "HEAD") == "main"
    files = git("show", "--name-only", "--format=", "drift/x").split()
    assert sorted(files) == ["aliases.yml", "docs/drafts/drift-triage-s.md", "reg.yml"]
    assert "payload.h2" in git("show", "drift/x:aliases.yml")
    assert not (repo / "aliases.yml").exists()
    with pytest.raises(triage.BranchRefused):
        triage.branch(report, repo, "MAIN", **kw)
    git("checkout", "-q", "--detach", "HEAD")  # a CI pull-request checkout
    triage.branch(report, repo, "drift/y", **kw)
    assert git("rev-parse", "--abbrev-ref", "HEAD") == "HEAD"


def test_chaos_eval_scores_with_mocks(data_dir: DataDir) -> None:
    cases = [
        c for c in chaos.load_cases() if c.name in {"e3-push-head-rename", "e3-push-before-removed"}
    ]
    fixtures = {h.name: h for h in _fixtures(data_dir)}
    out = chaos.run_eval(fixtures, load_registry(), data_dir.sink.hasher, cases, ("oracle", "swap"))
    o, s = out["mocks"]["oracle"], out["mocks"]["swap"]
    assert (o["renames_recovered"], o["hours_restored"], o["removals_flagged"]) == (1, 1, 1)
    assert o["clean_findings"] == 0 and s["wrong_aliases_accepted"] == 0
