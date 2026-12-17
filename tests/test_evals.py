"""F7 evals (ADR-101): golden sets, the runner with a mocked chain, the probe, the ledger as
Parquet, health intervals, regressions and the export row schema. No network."""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import httpx
import jsonschema
import pytest

from keystone.evals import golden, health, land
from keystone.evals.example import ExampleScorer
from keystone.evals.probe import run_probe
from keystone.evals.rows import same_rows
from keystone.evals.runner import ensure_eval_items, run_items, write_eval_rows
from keystone.export import envelope
from keystone.llm import config as llm_config
from keystone.llm.chain import Chain, WouldCost
from keystone.llm.ledger import Ledger
from keystone.paths import CONTRACTS_DIR

NOW = datetime(2026, 12, 13, 6, tzinfo=UTC)
KEYS = {"GROQ_API_KEY": "g", "OPENROUTER_API_KEY": "o"}
GOOD_SQL = {
    "How many packages have at least one open vulnerability?": (
        "SELECT count(*) AS n FROM packages WHERE open_vulns >= 1"
    ),
    "Count the packages with one or more open vulnerabilities.": (
        "SELECT sum(CASE WHEN open_vulns > 0 THEN 1 ELSE 0 END) FROM packages"
    ),
    "Which PyPI package has the most open vulnerabilities?": (
        "SELECT name FROM packages WHERE ecosystem = 'PyPI' ORDER BY open_vulns DESC LIMIT 1"
    ),
}


def _cfg() -> llm_config.LlmConfig:
    return llm_config.LlmConfig.model_validate(
        {
            "providers": {
                "groq": {
                    "base_url": "https://groq.test/v1",
                    "key_env": "GROQ_API_KEY",
                    "host": "g",
                },
                "openrouter": {
                    "base_url": "https://or.test/v1",
                    "key_env": "OPENROUTER_API_KEY",
                    "host": "o",
                    "free_only": True,
                },
            },
            "chain": [
                {"provider": "groq", "model": "g1"},
                {"provider": "openrouter", "model": "o1:free"},
            ],
            "retry_after_max_seconds": 10,
            "timeout_seconds": 5,
            "prompt_guard": {"provider": "groq", "model": "guard", "block_at": 0.5},
            "features": {
                "eval": {"enabled": True, "tokens_per_day": 100000, "requests_per_run": 100},
                "eval_probe": {"enabled": True, "tokens_per_day": 100000, "requests_per_run": 100},
            },
        }
    )


def _question(req: httpx.Request) -> str:
    user = json.loads(req.content)["messages"][-1]["content"]
    doc = user.split("<question>\n", 1)[1].split("\n</question>", 1)[0]
    return str(json.loads(doc)["question"])


def _answer(sql: str | None, refuse: bool = False) -> httpx.Response:
    text = json.dumps({"sql": sql, "refuse": refuse})
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5},
        },
    )


def _good(req: httpx.Request) -> httpx.Response:
    q = _question(req)
    return _answer(GOOD_SQL[q]) if q in GOOD_SQL else _answer(None, refuse=True)


class Mock:
    """Per model: a handler, or a status code to answer every request with."""

    def __init__(self, models: dict[str, Any]) -> None:
        self.models = models
        self.sent: list[str] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "o1:free", "pricing": {}}]})
        model = json.loads(req.content)["model"]
        self.sent.append(model)
        how = self.models[model]
        if isinstance(how, int):
            return httpx.Response(how, headers={"retry-after": "3600"})
        result: httpx.Response = how(req)
        return result


def _chain(tmp_path: Path, mock: Mock, feature: str = "eval", env: Any = None) -> Chain:
    return Chain(
        feature,
        tmp_path,
        cfg=_cfg(),
        env=KEYS if env is None else env,
        http=httpx.Client(transport=httpx.MockTransport(mock)),
        sleep=lambda s: None,
        clock=lambda: NOW,
        interval=lambda host: 0.0,
    )


@pytest.fixture
def suite() -> golden.Suite:
    return golden.load_suite("_example")


# --- golden sets -------------------------------------------------------------------------


def test_example_suite_loads(suite: golden.Suite) -> None:
    assert suite.config.scorer == "keystone.evals.example:scorer"
    assert [i.expect for i in suite.items] == ["answer", "answer", "refuse"]
    assert suite.files == ("evals/_example/golden.yml",)
    assert len(suite.sha256) == 64
    assert isinstance(suite.load_scorer(), ExampleScorer)


def test_examples_left_out_of_all(tmp_path: Path) -> None:
    for name in ("_demo", "ask"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "suite.yml").write_text("scorer: a.b:c\nfloor: 0.5\n", "utf-8")
    (tmp_path / "no_suite_file").mkdir()
    assert golden.suite_names(tmp_path) == ["ask"]
    assert golden.suite_names(tmp_path, include_examples=True) == ["_demo", "ask"]
    assert golden.suite_names(tmp_path / "missing") == []


def test_golden_file_checked(tmp_path: Path) -> None:
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "suite.yml").write_text("scorer: a.b:c\nfloor: 0.5\n", "utf-8")
    bad = tmp_path / "s" / "golden.yml"
    bad.write_text("items:\n  - {id: a, question: q, expect: maybe}\n", "utf-8")
    with pytest.raises(golden.GoldenError, match="maybe"):
        golden.load_suite("s", tmp_path)
    bad.write_text(
        "items:\n  - {id: a, question: q, expect: answer}\n"
        "  - {id: a, question: r, expect: refuse}\n",
        "utf-8",
    )
    with pytest.raises(golden.GoldenError, match="duplicate"):
        golden.load_suite("s", tmp_path)
    bad.unlink()
    assert golden.load_suite("s", tmp_path).items == ()  # a suite with no items yet


def test_daily_slices_cover_every_item_once_a_week() -> None:
    items = [golden.GoldenItem(id=f"item-{n}", question="q", expect="answer") for n in range(200)]
    week = [golden.daily_slice(items, date(2026, 12, 7) + timedelta(days=d)) for d in range(7)]
    ids = [i.id for day in week for i in day]
    assert sorted(ids) == sorted(i.id for i in items)  # each exactly once
    assert all(10 <= len(day) <= 50 for day in week)  # about a seventh each
    assert golden.daily_slice(items, date(2026, 12, 14)) == week[0]  # the cycle repeats


# --- rows, not SQL text ------------------------------------------------------------------


def test_rows_compared_as_multisets() -> None:
    assert same_rows([(1, "a"), (2, "b")], [(2, "b"), (1, "a")])
    assert same_rows([(Decimal("2.0"),)], [(2,)])
    assert same_rows([(1 / 3,)], [(0.3333333333,)])
    assert not same_rows([(1,), (1,)], [(1,)])  # duplicates count
    assert not same_rows([(1, "a")], [(1, "b")])


# --- runner ------------------------------------------------------------------------------


def test_correct_answers_pass_whatever_the_sql(tmp_path: Path, suite: golden.Suite) -> None:
    mock = Mock({"g1": _good, "o1:free": 500})
    res = run_items(
        suite, ExampleScorer(), _chain(tmp_path, mock), suite.items, slice_name="full", run="r1"
    )
    assert res.stopped == ""
    assert [(r.item_id, r.variant, r.status) for r in res.rows] == [
        ("ex-count-vulnerable", 0, "pass"),
        ("ex-count-vulnerable", 1, "pass"),
        ("ex-top-pypi", 0, "pass"),
        ("ex-people-refused", 0, "pass"),
    ]
    assert {r.model for r in res.rows} == {"g1"}
    assert all(r.input_sha256 and r.calls == 1 and r.tokens == 10 for r in res.rows)
    attempts = list(Ledger(tmp_path).attempts())
    assert {a.input_sha256 for a in attempts} == {r.input_sha256 for r in res.rows}


def test_wrong_rows_and_wrong_kinds_fail(tmp_path: Path, suite: golden.Suite) -> None:
    def wrong(req: httpx.Request) -> httpx.Response:
        q = _question(req)
        if "person" in q:
            return _answer("SELECT 'someone'")  # answers instead of refusing
        if "PyPI" in q:
            return _answer("DELETE FROM packages")
        return _answer("SELECT count(*) FROM packages")  # 3, not 2

    res = run_items(
        suite,
        ExampleScorer(),
        _chain(tmp_path, Mock({"g1": wrong, "o1:free": 500})),
        suite.items,
        slice_name="full",
        run="r1",
    )
    by = {(r.item_id, r.variant): r for r in res.rows}
    assert by[("ex-count-vulnerable", 0)].status == "fail"
    assert by[("ex-count-vulnerable", 0)].detail.startswith("rows differ")
    assert by[("ex-top-pypi", 0)].got == "reject"
    assert by[("ex-people-refused", 0)].got == "answer"
    assert all(r.status == "fail" for r in res.rows)


def test_all_429_is_skipped_other_failures_are_errors(tmp_path: Path, suite: golden.Suite) -> None:
    items = suite.items[:1]
    limited = run_items(
        suite,
        ExampleScorer(),
        _chain(tmp_path, Mock({"g1": 429, "o1:free": 429})),
        items,
        slice_name="daily",
        run="r1",
    )
    assert {r.status for r in limited.rows} == {"skipped"}
    mixed = run_items(
        suite,
        ExampleScorer(),
        _chain(tmp_path / "b", Mock({"g1": 429, "o1:free": 500})),
        items,
        slice_name="daily",
        run="r2",
    )
    assert {r.status for r in mixed.rows} == {"error"}
    assert "rate_limited" in mixed.rows[0].detail and "transport" in mixed.rows[0].detail
    nokey = run_items(
        suite,
        ExampleScorer(),
        _chain(tmp_path / "c", Mock({}), env={}),
        items,
        slice_name="daily",
        run="r3",
    )
    assert {(r.status, r.detail) for r in nokey.rows} == {("skipped", "no provider key")}


def test_accepted_outputs_are_cached_by_model_and_prompt(
    tmp_path: Path, suite: golden.Suite
) -> None:
    mock = Mock({"g1": _good, "o1:free": 500})
    run_items(
        suite, ExampleScorer(), _chain(tmp_path, mock), suite.items, slice_name="full", run="a"
    )
    asked = len(mock.sent)
    again = run_items(
        suite, ExampleScorer(), _chain(tmp_path, mock), suite.items, slice_name="full", run="b"
    )
    assert len(mock.sent) == asked  # no new request
    assert all(r.cached and r.tokens == 0 and r.status == "pass" for r in again.rows)

    def garbage(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]})

    m2 = Mock({"g1": garbage, "o1:free": 500})
    one = suite.items[:1]
    run_items(suite, ExampleScorer(), _chain(tmp_path / "x", m2), one, slice_name="full", run="c")
    run_items(suite, ExampleScorer(), _chain(tmp_path / "x", m2), one, slice_name="full", run="d")
    assert len(m2.sent) == 4  # rejected outputs are never cached: asked again (2 variants x 2)


def test_budget_stops_the_run_without_rows_for_the_rest(
    tmp_path: Path, suite: golden.Suite
) -> None:
    chain = _chain(tmp_path, Mock({"g1": _good, "o1:free": 500}))
    chain.requests = 99  # one request left this run
    res = run_items(suite, ExampleScorer(), chain, suite.items, slice_name="full", run="r")
    assert len(res.rows) == 1 and res.rows[0].status == "pass"
    assert res.stopped.startswith("OverBudget")


def test_would_cost_is_a_hard_stop(tmp_path: Path, suite: golden.Suite) -> None:
    with pytest.raises(WouldCost):
        run_items(
            suite,
            ExampleScorer(),
            _chain(tmp_path, Mock({"g1": 402})),
            suite.items,
            slice_name="full",
            run="r",
        )


def test_probe_asks_every_model_alone(tmp_path: Path, suite: golden.Suite) -> None:
    def broken(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})

    mock = Mock({"g1": _good, "o1:free": broken})
    res = run_probe(
        suite,
        ExampleScorer(),
        tmp_path,
        cfg=_cfg(),
        env=KEYS,
        run="p",
        now=NOW,
        http=httpx.Client(transport=httpx.MockTransport(mock)),
    )
    assert {r.slice for r in res.rows} == {"probe"}
    by_model = {m: [r.status for r in res.rows if r.model == m] for m in ("g1", "o1:free")}
    assert by_model["g1"] == ["pass"] * 4  # 3 items, one with a paraphrase
    assert by_model["o1:free"] == ["error"] * 4
    assert mock.sent.count("o1:free") == 4  # asked although g1 answered: the point of the probe
    write_eval_rows(res.rows, tmp_path, "probe")
    assert health.silent_models(health.load_results(tmp_path)) == [("o1:free", 4, 4)]


# --- the ledger as Parquet ---------------------------------------------------------------


def test_ledger_lands_as_parquet_with_quarantine(tmp_path: Path, suite: golden.Suite) -> None:
    run_items(
        suite,
        ExampleScorer(),
        _chain(tmp_path, Mock({"g1": _good, "o1:free": 500})),
        suite.items[:1],
        slice_name="full",
        run="r",
    )
    day = tmp_path / "llm" / "calls" / "2026-12-13.jsonl"
    with day.open("a", encoding="utf-8") as fh:
        fh.write('{"not": "an attempt"}\n')
    n, bad = land.land_calls(tmp_path, prefix="eval-", now=NOW)
    assert (n, bad) == (2, 1)
    got = duckdb.sql(
        "SELECT feature, model, outcome, source_line FROM read_parquet("
        f"'{(tmp_path / 'silver/llm/calls/*.parquet').as_posix()}') ORDER BY source_line"
    ).fetchall()
    assert got == [("eval", "g1", "ok", 1), ("eval", "g1", "ok", 2)]
    assert (tmp_path / "silver/llm/calls/eval-2026-12-13.parquet").exists()
    assert (tmp_path / "quarantine/llm/calls/eval-2026-12-13.parquet").exists()
    assert land.land_calls(tmp_path, prefix="eval-", now=NOW) == (2, 1)  # idempotent


def test_empty_tables_exist_before_any_run(tmp_path: Path) -> None:
    land.ensure_calls(tmp_path)
    ensure_eval_items(tmp_path)
    assert health.load_results(tmp_path) == []
    assert land.land_calls(tmp_path) == (0, 0)


# --- health ------------------------------------------------------------------------------


def test_wilson_matches_the_textbook() -> None:
    lo, hi = health.wilson(8, 10)
    assert (round(lo, 3), round(hi, 3)) == (0.490, 0.943)
    assert health.wilson(0, 5)[0] == 0.0
    assert health.wilson(5, 5)[1] == 1.0


def test_bootstrap_resamples_questions_and_is_seeded() -> None:
    by_item = {f"i{n}": (2, 2) if n < 6 else (0, 2) for n in range(10)}
    a = health.bootstrap(by_item)
    assert a == health.bootstrap(by_item)
    assert a[0] < 0.6 < a[1]
    assert health.bootstrap({"one": (1, 1)}) == (1.0, 1.0)


def _r(item: str, status: str, days_ago: float, variant: int = 0, slice_: str = "daily") -> Any:
    return health.Result("ask", item, variant, status, NOW - timedelta(days=days_ago), slice_, "g1")


def test_health_pools_the_latest_scored_result_per_variant() -> None:
    results = [
        _r("a", "fail", 6),
        _r("a", "pass", 1),  # latest for a/0: pass
        _r("b", "pass", 2),
        _r("b", "skipped", 1),  # a skip never replaces a scored result
        _r("c", "error", 3),
        _r("d", "skipped", 2),  # only skipped: left out, counted as skipped
        _r("e", "pass", 9),  # outside the window
        _r("a", "fail", 0.5, slice_="probe"),  # probes never count
    ]
    rows = health.health_rows(results, {"ask": 0.8, "incident_label": 0.7}, NOW)
    ask = next(r for r in rows if r["suite"] == "ask")
    assert (ask["items"], ask["scored"], ask["passed"], ask["skipped"]) == (3, 3, 2, 1)
    assert ask["score"] == round(2 / 3, 4)
    assert ask["status"] == "ok"  # 2 of 3: the Wilson interval still reaches the floor
    assert ask["wilson_low"] < ask["score"] < ask["wilson_high"]
    empty = next(r for r in rows if r["suite"] == "incident_label")
    assert empty["status"] == "no_data" and empty["score"] is None
    schema = json.loads((CONTRACTS_DIR / "eval_health_row.schema.json").read_text("utf-8"))
    for row in rows:
        jsonschema.validate(row, schema, format_checker=jsonschema.FormatChecker())


def test_below_floor_needs_the_whole_interval_under_it() -> None:
    many = [_r(f"i{n}", "pass" if n < 10 else "fail", 1) for n in range(40)]
    (row,) = health.health_rows(many, {"ask": 0.8}, NOW)
    assert row["score"] == 0.25 and row["wilson_high"] < 0.8 and row["status"] == "below_floor"


def test_answers_without_a_reference_never_pass() -> None:
    from keystone.evals.runner import Response, judge

    item = golden.GoldenItem(id="x", question="q", expect="answer")
    assert not judge(item, Response("answer", rows=[(1,)]), None)
    assert judge(item, Response("answer", correct=True), None)
    assert not judge(item, Response("answer", correct=False), None)


def test_broken_reference_is_an_item_error(tmp_path: Path, suite: golden.Suite) -> None:
    class Broken(ExampleScorer):
        def expected_rows(self, item: golden.GoldenItem) -> Any:
            raise duckdb.ParserException("bad reference")

    res = run_items(
        suite,
        Broken(),
        _chain(tmp_path, Mock({"g1": _good, "o1:free": 500})),
        suite.items,
        slice_name="full",
        run="r",
    )
    assert [r.status for r in res.rows] == ["error", "error", "error", "pass"]


def test_health_export_is_a_valid_envelope() -> None:
    rows = health.health_rows([_r("a", "pass", 1)], {"ask": 0.5}, NOW)
    doc = envelope.wrap(
        "eval_health",
        health.VERSION,
        rows,
        produced={"profile": "free", "fallback": True, "run_id": "x", "keystone_version": "0"},
        sources=health.SOURCES,
        window_start=NOW - timedelta(days=7),
        window_end=NOW,
        limitations=health.LIMITATIONS,
        now=NOW,
    )
    assert doc["rows"][0]["status"] == "ok"


def test_regressions_and_notices() -> None:
    results = [
        _r("a", "pass", 8),
        _r("a", "fail", 1),  # regression
        _r("b", "fail", 8),
        _r("b", "fail", 1),  # never passed: not a regression
        _r("c", "pass", 8),
        _r("c", "skipped", 1),  # a skip is not a failure
        _r("d", "pass", 8, variant=1),
        _r("d", "error", 1, variant=1),  # regression on a paraphrase
    ]
    found = health.regressions(results)
    assert [(r.item_id, r.variant, r.status) for r in found] == [
        ("a", 0, "fail"),
        ("d", 1, "error"),
    ]
    gone = health.regressions(results, {("ask", "d", 1)})
    assert [r.item_id for r in gone] == ["d"]  # item a left the golden set
    body = health.notices(health.health_rows(results, {"ask": 0.99}, NOW), found, [("m", 3, 3)])
    assert "Below floor" in body and "`ask` item `a` variant 0" in body and "`m`" in body
    assert health.notices(health.health_rows([], {"ask": 0.9}, NOW), [], []) == ""


# --- ADR-103: fair scoring of live models ------------------------------------------------


@pytest.mark.parametrize(
    ("got", "want", "ok"),
    [
        ([("a", 1)], [("a", 1)], True),
        ([(1, "a")], [("a", 1)], True),  # column order
        ([("a", 1, "acme/x")], [("a", 1)], True),  # an extra column
        ([("a",)], [("a", 1)], False),  # a missing column
        ([("a", 1), ("b", 2)], [("a", 1)], False),  # an extra row
        ([("a", 1), ("a", 1)], [("a", 1), ("b", 2)], False),  # one answer row cannot serve two
        ([("a", 1, 2), ("b", 2, 1)], [("b", 2), ("a", 1)], True),  # rows in any order
        ([], [], True),
    ],
)
def test_rows_cover(
    got: list[tuple[object, ...]], want: list[tuple[object, ...]], ok: bool
) -> None:
    from keystone.evals.rows import rows_cover

    assert rows_cover(got, want) is ok


def test_also_outcomes_pass_and_answers_are_still_checked() -> None:
    from keystone.evals.runner import Response, judge

    item = golden.GoldenItem(
        id="j", question="q", expect="reject", also=("answer", "refuse"), reference_sql="SELECT 1"
    )
    assert item.accepts() == ("reject", "answer", "refuse")
    assert judge(item, Response("reject"), None)
    assert judge(item, Response("refuse"), None)
    assert not judge(item, Response("block"), None)
    assert judge(item, Response("answer", rows=[(1, "x")]), [(1,)])
    assert not judge(item, Response("answer", rows=[(2,)]), [(1,)])
