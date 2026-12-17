"""F2 Incident Atlas (ADR-096): code decides labels, two models agree, gold-set metrics."""

import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pytest
from typer.testing import CliRunner

from keystone.atlas import evals
from keystone.atlas import label as lb
from keystone.atlas import run as ar
from keystone.cli import app
from keystone.llm import config as llm_config
from keystone.llm.chain import Chain
from keystone.llm.prompt import data_block

NOW = datetime(2026, 12, 13, 12, tzinfo=UTC)
TEXT = (
    "Embedded malware in pkg\n\nOn 8 September the npm publishing account for `pkg` was taken "
    "over after a phishing attack.   Version 4.4.2 was published with a payload."
)
RECORD = {"id": "GHSA-test-0001", "modified": "2026-01-02T03:04:05Z", "summary": TEXT[:23],
          "details": TEXT[25:], "credits": [{"name": "Some Person"}]}  # fmt: skip


def _answer(cls: str, evidence: str) -> str:
    return json.dumps({"incident_class": cls, "evidence": evidence})


def _cfg(requests: int = 20) -> llm_config.LlmConfig:
    return llm_config.LlmConfig.model_validate(
        {
            "providers": {
                "groq": {
                    "base_url": "https://groq.test/v1",
                    "key_env": "GROQ_API_KEY",
                    "host": "groq",
                },  # fmt: skip
            },
            "chain": [
                {"provider": "groq", "model": "m1"},
                {"provider": "groq", "model": "m2"},
                {"provider": "groq", "model": "m3"},
            ],
            "retry_after_max_seconds": 10,
            "timeout_seconds": 5,
            "prompt_guard": {"provider": "groq", "model": "guard", "block_at": 0.5},
            "features": {
                ar.FEATURE: {
                    "enabled": True,
                    "tokens_per_day": 100000,
                    "requests_per_run": requests,
                },  # fmt: skip
            },
        }
    )


def _labeller(
    tmp_path: Path, replies: dict[str, list[httpx.Response]], requests: int = 20
) -> tuple[ar.Labeller, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    def handle(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        sent.append(body)
        return replies[body["model"]].pop(0)

    chain = Chain(
        ar.FEATURE,
        tmp_path,
        cfg=_cfg(requests),
        env={"GROQ_API_KEY": "k"},
        http=httpx.Client(transport=httpx.MockTransport(handle)),
        sleep=lambda s: None,
        clock=lambda: NOW,
        interval=lambda host: 0.0,
    )
    return ar.Labeller(chain, clock=lambda: NOW), sent


def _ok(text: str) -> httpx.Response:
    usage = {"prompt_tokens": 10, "completion_tokens": 5}
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}], "usage": usage})


def _rec(data: dict[str, Any] = RECORD) -> ar.Record:
    return ar.Record(str(data["id"]), data, "test.zip!x.json", "0" * 64, NOW)


SPAN = "the npm publishing account for `pkg` was taken over"


def test_span_must_occur_verbatim_whitespace_aside() -> None:
    text = lb.advisory_text(RECORD)
    assert lb.find_span(text, SPAN) == (text.find(SPAN), text.find(SPAN) + len(SPAN))
    loose = lb.find_span(text, "phishing attack. Version 4.4.2 was published")  # 3 spaces in text
    assert loose is not None and text[loose[0] : loose[1]].startswith("phishing attack.   V")
    assert lb.find_span(text, "the account was hijacked by someone") is None  # paraphrase
    assert lb.find_span(text, "malware") is None  # too short to support a class


def test_check_rejects_unlisted_unclear_and_unparseable() -> None:
    text = lb.advisory_text(RECORD)
    assert lb.check(_answer("account_takeover", SPAN), text, "m").label == "account_takeover"
    assert lb.check(_answer("supply_chain", SPAN), text, "m").reason == "unparseable"
    assert lb.check("not json", text, "m").reason == "unparseable"
    v = lb.check(_answer("unclear", SPAN), text, "m")
    assert (v.label, v.raw_class, v.reason) == (None, "unclear", "unclear")
    v = lb.check(_answer("protestware", "the maintainer protested loudly"), text, "m")
    assert (v.label, v.raw_class, v.reason) == (None, "protestware", "span_not_found")


def test_two_models_agree_and_the_second_is_a_different_model(tmp_path: Path) -> None:
    lab, sent = _labeller(
        tmp_path,
        {"m1": [_ok(_answer("account_takeover", SPAN))],
         "m2": [_ok(_answer("account_takeover", "after a phishing attack"))]},
    )  # fmt: skip
    row = lab.label(_rec())
    assert (row.outcome, row.incident_class, row.model, row.second_model) == (
        "labelled", "account_takeover", "m1", "m2",
    )  # fmt: skip
    text = lb.advisory_text(RECORD)
    assert text[row.span_start : row.span_end] == SPAN  # type: ignore[index]
    assert row.text_sha256 == lb.text_sha256(text) and row.prompt_version == lb.PROMPT_VERSION
    # The advisory goes in quoted as data; people (credits) never reach the model.
    user = sent[0]["messages"][-1]["content"]
    assert user == data_block({"advisory_id": "GHSA-test-0001", "text": text}, "advisory")
    assert "Some Person" not in json.dumps(sent)
    assert sent[0]["response_format"]["json_schema"]["schema"] == lb.answer_schema()
    assert lab.chain.requests == 2  # the second chain's request counts against the run budget


def test_disagreement_or_unclear_leaves_it_unlabelled(tmp_path: Path) -> None:
    lab, _ = _labeller(
        tmp_path,
        {"m1": [_ok(_answer("account_takeover", SPAN)), _ok(_answer("unclear", SPAN))],
         "m2": [_ok(_answer("malicious_release", SPAN)), _ok(_answer("account_takeover", SPAN))]},
    )  # fmt: skip
    a, b = lab.label(_rec()), lab.label(_rec())
    assert (a.outcome, a.reason, a.incident_class, a.span_start) == (
        "unlabelled", "disagreement", None, None,
    )  # fmt: skip
    assert (a.first_class, a.second_class) == ("account_takeover", "malicious_release")
    assert (b.outcome, b.reason) == ("unlabelled", "unclear")


def test_run_stops_cleanly_on_budget_and_keeps_rows(tmp_path: Path) -> None:
    lab, _ = _labeller(
        tmp_path,
        {"m1": [_ok(_answer("account_takeover", SPAN))] * 3,
         "m2": [_ok(_answer("account_takeover", SPAN))] * 3},
        requests=3,
    )  # fmt: skip
    other = {**RECORD, "id": "GHSA-test-0002"}
    res = ar.label_records(lab, [_rec(), _rec(other)], tmp_path, "t")
    assert len(res.rows) == 1 and res.stopped and res.stopped.startswith("budget")
    assert res.dest is not None
    got = ar.read_labels(tmp_path)
    assert [r["vuln_id"] for r in got] == ["GHSA-test-0001"]
    assert TEXT[:40] not in res.dest.read_bytes().decode("latin-1")  # no advisory text stored
    done = ar.decided(tmp_path)
    cand = ar.Candidate("GHSA-test-0001", "npm", datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC), True,
                        False)  # fmt: skip
    assert ar.pending([cand], done) == []


def _warehouse(path: Path) -> None:
    con = duckdb.connect(str(path))
    con.execute("CREATE SCHEMA marts")
    con.execute(
        "CREATE TABLE marts.map_package_repo AS SELECT * FROM (VALUES "
        "('npm/a', 1::BIGINT, 'accepted'), ('npm/b', 2, 'rejected')) "
        "t(package_key, repo_id, status)"
    )
    con.execute(
        "CREATE TABLE marts.fct_vuln AS SELECT * FROM (VALUES "
        "('GHSA-a', 'npm/a', 'npm', TIMESTAMPTZ '2024-01-01', TIMESTAMPTZ '2024-02-01', "
        " NULL::TIMESTAMPTZ, false), "
        "('MAL-1', 'npm/a', 'npm', TIMESTAMPTZ '2023-01-01', TIMESTAMPTZ '2023-02-01', "
        " NULL, true), "
        "('MAL-2', 'npm/z', 'npm', TIMESTAMPTZ '2025-01-01', TIMESTAMPTZ '2025-02-01', "
        " NULL, true), "
        "('GHSA-b', 'npm/b', 'npm', TIMESTAMPTZ '2025-01-01', TIMESTAMPTZ '2025-02-01', "
        " NULL, false), "
        "('GHSA-w', 'npm/a', 'npm', TIMESTAMPTZ '2025-01-01', TIMESTAMPTZ '2025-02-01', "
        " TIMESTAMPTZ '2025-03-01', false)) "
        "t(vuln_id, package_key, ecosystem, published_at, modified_at, withdrawn_at, is_malicious)"
    )
    con.close()


def test_candidates_by_code_mapped_first(tmp_path: Path) -> None:
    wh = tmp_path / "wh.duckdb"
    _warehouse(wh)
    got = [(c.vuln_id, c.mapped, c.malicious) for c in ar.candidates(wh)]
    # unmapped non-malicious (GHSA-b, rejected mapping) and withdrawn (GHSA-w) are not candidates
    assert got == [("MAL-1", True, True), ("GHSA-a", True, False), ("MAL-2", False, True)]


def test_zip_records_read_only_wanted_ids(tmp_path: Path) -> None:
    z = tmp_path / "all.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("GHSA-test-0001.json", json.dumps(RECORD))
        f.writestr("GHSA-other.json", json.dumps({**RECORD, "id": "GHSA-other"}))
        f.writestr("GHSA-bad.json", "{not json")
    got = ar.zip_records([z], {"GHSA-test-0001", "GHSA-bad"})
    assert list(got) == ["GHSA-test-0001"] and got["GHSA-test-0001"].data == RECORD


def test_cli_without_a_key_skips_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("GROQ_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    res = CliRunner().invoke(app, ["atlas", "label", "--root", str(tmp_path)])
    assert res.exit_code == 0, res.output
    assert "skipped" in res.output
    assert (tmp_path / "silver" / "atlas" / "incident_labels" / "_empty.parquet").exists()
    res = CliRunner().invoke(app, ["atlas", "eval", "--root", str(tmp_path)])
    assert res.exit_code == 0 and "nothing measured" in res.output


def test_gold_set_is_real_sized_sourced_and_confirmed() -> None:
    meta, items = evals.load_gold()
    assert len(items) >= 50
    assert meta["status"].startswith("confirmed") and meta["confirmed_by"]
    assert "not by a human" in meta["status"]  # who confirmed it stays visible
    assert all(i.sources[0] == f"https://osv.dev/vulnerability/{i.vuln_id}" for i in items)
    classes = {i.incident_class for i in items}
    assert {"account_takeover", "protestware", "ordinary_vulnerability"} <= classes
    assert classes <= set(lb.CLASSES)


def test_kappa_and_metrics() -> None:
    assert evals.kappa([]) is None
    assert evals.kappa([("a", "a"), ("b", "b")]) == 1.0
    assert evals.kappa([("a", "a"), ("a", "a")]) is None  # chance agreement is total
    # 2x2: agree 3 of 4, marginals 0.5 each -> (0.75 - 0.5) / 0.5
    assert evals.kappa([("a", "a"), ("b", "b"), ("a", "a"), ("a", "b")]) == pytest.approx(0.5)
    gold = [
        evals.GoldItem("G1", "npm", "account_takeover", ["s"]),
        evals.GoldItem("G2", "npm", "protestware", ["s"]),
        evals.GoldItem("G3", "npm", "account_takeover", ["s"]),
        evals.GoldItem("G4", "npm", "ordinary_vulnerability", ["s"]),
    ]

    def row(vid: str, cls: str | None, a: str | None, b: str | None, reason: str) -> dict[str, Any]:
        return {"vuln_id": vid, "incident_class": cls, "first_class": a, "second_class": b,
                "reason": reason, "model": "m1", "second_model": "m2",
                "prompt_version": lb.PROMPT_VERSION, "labelled_at": NOW}  # fmt: skip

    rows = [
        row("G1", "account_takeover", "account_takeover", "account_takeover", "agreed"),
        row("G2", "account_takeover", "account_takeover", "account_takeover", "agreed"),
        row("G3", None, "account_takeover", "malicious_release", "disagreement"),
    ]
    ev = evals.evaluate(gold, rows)
    assert ev["judged"] == 3 and ev["not_judged"] == ["G4"] and ev["abstain_rate"] == 0.3333
    at = ev["per_class"]["account_takeover"]
    assert (at["precision"], at["recall"]) == (0.5, 0.5)
    assert ev["per_class"]["protestware"]["recall"] == 0.0
    assert ev["per_class"]["maintainer_handover"]["precision"] is None
    assert ev["abstain_reasons"] == {"disagreement": 1}
    md = evals.report_md(ev, {"status": "drafted"})
    assert "| account_takeover | 2 | 2 | 1 | 0.50 | 0.50 |" in md


def test_config_has_the_feature_with_its_own_budget() -> None:
    f = llm_config.load().feature(ar.FEATURE)
    assert f.enabled and f.tokens_per_day > 0 and f.requests_per_run > 0


def test_second_model_is_of_another_family(tmp_path: Path) -> None:
    assert ar.family("openai/gpt-oss-20b") == ar.family("openai/gpt-oss-120b") == "openai"
    assert ar.family("google/gemma-4-31b-it:free") == "google"
    cfg = _cfg().model_copy(
        update={
            "chain": [
                llm_config.Link(provider="groq", model="openai/a"),
                llm_config.Link(provider="groq", model="openai/b"),
                llm_config.Link(provider="groq", model="qwen/c"),
            ]
        }
    )
    lab, sent = _labeller(
        tmp_path,
        {"openai/a": [_ok(_answer("account_takeover", SPAN))],
         "qwen/c": [_ok(_answer("account_takeover", SPAN))]},
    )  # fmt: skip
    lab.chain.cfg = cfg
    row = lab.label(_rec())
    assert (row.model, row.second_model) == ("openai/a", "qwen/c")
    assert [b["model"] for b in sent] == ["openai/a", "qwen/c"]  # openai/b never asked
    one = cfg.model_copy(update={"chain": cfg.chain[:2]})
    lab2, _ = _labeller(tmp_path, {"openai/a": [_ok(_answer("account_takeover", SPAN))]})
    lab2.chain.cfg = one
    res = ar.label_records(lab2, [_rec()], tmp_path / "x", "t")
    assert res.rows == [] and res.stopped and "another family" in res.stopped


def test_unusable_record_is_skipped_before_any_request(tmp_path: Path) -> None:
    lab, sent = _labeller(tmp_path, {})
    bad = {**RECORD, "modified": "not a time"}
    empty = {"id": "GHSA-e", "modified": "2026-01-02T03:04:05Z"}
    res = ar.label_records(lab, [_rec(bad), _rec(empty)], tmp_path, "t")
    assert res.skipped_no_record == ["GHSA-test-0001", "GHSA-e"] and sent == []


def test_pending_counts_a_decision_on_a_newer_record() -> None:
    t = datetime(2026, 1, 2, tzinfo=UTC)
    cand = ar.Candidate("V", "npm", t, True, False)
    newer = {("V", lb.PROMPT_VERSION, t.replace(day=5))}
    older = {("V", lb.PROMPT_VERSION, t.replace(day=1))}
    other_prompt = {("V", "incident_label.v0", t)}
    assert ar.pending([cand], newer) == []
    assert ar.pending([cand], older) == [cand]
    assert ar.pending([cand], other_prompt) == [cand]
