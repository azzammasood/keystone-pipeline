"""The signal explainer (F4, ADR-098): exact shares, counterfactuals, movement, and the prose."""

import json
import random
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
from typer.testing import CliRunner

from keystone.cli import app
from keystone.export import envelope, site
from keystone.llm import config as llm_config
from keystone.llm.chain import Chain, WouldCost
from keystone.paths import CONTRACTS_DIR
from keystone.score import backtest, model
from keystone.score import explain as ex
from keystone.score import explain_prose as ep

CUT = "2026-10-01T00:00:00+00:00"
PREV_CUT = "2026-09-01T00:00:00+00:00"
PRODUCED = {"profile": "free", "fallback": True, "run_id": "r1", "keystone_version": "0"}


def _comps(rng: random.Random) -> list[dict[str, Any]]:
    out = []
    for name, w in model.WEIGHTS.items():
        on = rng.random() < 0.8
        sub = rng.randint(0, 10_000) / 10_000 if on else None
        out.append({"name": name, "available": on, "sub": sub, "weight": w, "reason": "r"})
    if not any(c["available"] for c in out):
        out[0].update(available=True, sub=0.5)
    return out


def _score(comps: list[dict[str, Any]], cut: str = CUT, rid: int = 1) -> dict[str, Any]:
    avail = [(c["weight"], c["sub"]) for c in comps if c["available"]]
    return {
        "repo_id": rid,
        "score_version": "score_v1",
        "cut": cut,
        "fragility": model.weighted_fragility(avail),
        "criticality": None,
        "risk": None,
        "coverage": 1.0,
        "note": "signals only; not a prediction",
        "components": comps,
    }


def _frag_with(comps: list[dict[str, Any]], name: str, sub: float) -> float:
    return model.weighted_fragility(
        [(c["weight"], sub if c["name"] == name else c["sub"]) for c in comps if c["available"]]
    )


def test_flag_rule_matches_the_backtest() -> None:
    assert ex.FLAG_PERCENTILE == backtest.FLAG_PERCENTILE
    pop = [10.0, 20.0, 20.0, 35.5, 90.0]
    for v in pop:
        assert ex.percentile(v, pop) == backtest.percentile(v, pop)


@pytest.mark.parametrize("seed", range(300))
def test_properties_shares_sum_to_one_and_counterfactuals_cross(seed: int) -> None:
    rng = random.Random(seed)
    comps = _comps(rng)
    s = _score(comps)
    f = s["fragility"]
    n = rng.choice([1, 2, 5, 9, 10, 11, 30, 200])
    others = [round(rng.uniform(0, 100), 2) for _ in range(n - 1)]
    if rng.random() < 0.3 and others:  # ties with the repository's own value
        others[0] = f
    e = ex.explain(s, [*others, f])
    assert e is not None
    avail = [d for d in e["drivers"] if d["available"]]
    if f > 0:
        assert sum(d["share"] for d in avail) == pytest.approx(1.0, abs=1e-9)
    assert sum(d["effective_weight"] for d in avail) == pytest.approx(1.0, abs=1e-9)
    assert abs(sum(d["points"] for d in avail) - f) <= 0.005 + 1e-9
    # the flag rule is the backtest's, on the same population
    assert e["in_top_decile"] == (backtest.percentile(f, [*others, f]) >= 90)
    target = e["outside_top_decile_at_most"]
    if target is not None:
        assert not ex.in_top_decile(target, others)
        if target < 100:
            assert ex.in_top_decile(round(target + 0.01, 2), others)
    for d in avail:
        cf = d["counterfactual"]
        if not e["in_top_decile"]:
            assert cf["reachable"] and cf["needed_sub"] is None
            continue
        if cf["reachable"]:
            need = cf["needed_sub"]
            assert 0 <= need < d["sub"]
            after = _frag_with(comps, d["name"], need)
            assert not ex.in_top_decile(after, others)  # recomputed: really out
            above = round(need + 1 / ex.GRID, 4)
            if above <= d["sub"]:  # and it is the highest such sub-score on the grid
                assert ex.in_top_decile(_frag_with(comps, d["name"], above), others)
            assert cf["change"] == pytest.approx(need - d["sub"], abs=1e-4)
        else:
            assert cf["needed_sub"] is None
            if target is not None:  # even a sub-score of 0 keeps it in the top decile
                assert ex.in_top_decile(_frag_with(comps, d["name"], 0.0), others)
    # the template's text always passes the shared prose checks (text() raises otherwise)
    got = ep.text(e, "owner/name")
    assert got["source"] == "template" and got["sentences"]


def test_explains_a_real_score_and_withholds_without_fragility() -> None:
    sig = {
        "actor_data": True,
        "maint_actions": 40,
        "maint_version": "m1",
        "top1": 0.8,
        "top3": 0.95,
        "first_half_actors": 4,
        "departed": 2,
        "new_actors": 1,
        "releases": 0,
        "eras": ["E2"],
        "members_added_6m": 0,
        "opened": 10,
        "closed": 2,
    }
    s = model.score(1, CUT, sig).as_dict()
    e = ex.explain(s, [s["fragility"], 10.0, 12.0])
    assert e is not None and e["fragility"] == s["fragility"]
    top = e["drivers"][0]
    assert top["name"] == "concentration" and top["share"] > 0.5
    assert [d["name"] for d in e["drivers"] if not d["available"]][-1] == "vulnerabilities"
    none = model.score(2, CUT, {}).as_dict()
    assert none["fragility"] is None and ex.explain(none, [1.0]) is None


def test_a_population_of_one_cannot_leave_the_top_decile() -> None:
    s = _score([{"name": "concentration", "available": True, "sub": 0.5, "weight": 0.3}])
    e = ex.explain(s, [s["fragility"]])
    assert e is not None and e["in_top_decile"] and e["outside_top_decile_at_most"] is None
    assert e["drivers"][0]["counterfactual"]["reachable"] is False
    assert "too few" in " ".join(ep.template(e))


def test_movement_needs_an_earlier_scored_cut_and_carries_forward() -> None:
    now = _score(
        [
            {"name": "concentration", "available": True, "sub": 0.8, "weight": 0.3},
            {"name": "release_recency", "available": True, "sub": 0.2, "weight": 0.1},
        ]
    )
    prev = _score(
        [
            {"name": "concentration", "available": True, "sub": 0.6, "weight": 0.3},
            {"name": "members_added", "available": True, "sub": 1.0, "weight": 0.05},
        ],
        PREV_CUT,
    )
    m = ex.movement(now, prev)
    assert m is not None and m["previous_cut"] == PREV_CUT
    assert m["fragility_change"] == round(now["fragility"] - prev["fragility"], 2)
    by = {c["name"]: c for c in m["components"]}
    assert by["concentration"]["sub_change"] == pytest.approx(0.2)
    assert by["members_added"]["sub_change"] is None  # not available now
    assert ex.movement(now, {**prev, "cut": CUT}) is None  # same cut: no movement
    assert ex.movement(now, {**prev, "fragility": None}) is None
    # a page published at the same cut keeps comparing with the cut before it
    e = ex.explain(now, [now["fragility"]], prev)
    assert e is not None
    doc = {"rows": [{**now, "explanation": e}]}
    back = site.previous_scores(doc, CUT)[1]
    assert back["cut"] == PREV_CUT and back["fragility"] == prev["fragility"]
    assert ex.movement(now, back) == m
    assert site.previous_scores({"rows": [prev]}, CUT)[1] is prev
    assert site.previous_scores(None, CUT) == {}


def _flagged() -> dict[str, Any]:
    comps = [
        {"name": "concentration", "available": True, "sub": 0.9, "weight": 0.3},
        {"name": "release_recency", "available": True, "sub": 0.5, "weight": 0.1},
        {"name": "members_added", "available": True, "sub": 0.0, "weight": 0.05},
        {"name": "vulnerabilities", "available": False, "sub": None, "weight": 0.15},
    ]
    s = _score(comps)
    others = [float(x) for x in range(5, 50, 2)]
    prev = _score([{**c, "sub": 0.5} if c["available"] else c for c in comps], PREV_CUT)
    e = ex.explain(s, [*others, s["fragility"]], prev)
    assert e is not None and e["in_top_decile"]
    return e


GOOD = json.dumps(
    {
        "order": ["release_recency", "concentration"],
        "sentences": {
            "concentration": "Maintenance work sits with few accounts ({share} of the signal; "
            "sub-score {sub}); more people reviewing releases lowers it.",
            "release_recency": "Time since the last release adds {share}; a new release lowers it.",
        },
    }
)


def test_model_orders_and_words_code_fills_the_numbers(tmp_path: Path) -> None:
    e = _flagged()
    asked: list[str] = []

    def ask(system: str, user: str) -> str:
        asked.append(user)
        return "Sure:\n" + GOOD

    got = ep.text(e, "o/r", ask=ask, answered_by=lambda: "g1", cache_dir=tmp_path)
    assert got["source"] == "model" and got["model"] == "g1"
    body = got["sentences"]
    assert body[1].startswith("Time since the last release adds ")
    assert "{" not in " ".join(body)
    f = ep.facts(e, "o/r")
    pct = {d["driver"]: d["share_pct"] for d in f["drivers"]}
    assert f"{pct['concentration']}%" in body[2]
    assert "<facts>" in asked[0] and "o/r" not in asked[0]  # no third-party name sent
    # the counterfactual and movement sentences are the template's
    assert any("or lower would move it out of the top decile" in s for s in body)
    assert body[-1].startswith("Since the previous cut of 2026-09-01")
    # cached: the same facts never ask twice
    again = ep.text(e, "o/r", ask=lambda s, u: pytest.fail("asked again"), cache_dir=tmp_path)
    assert again["sentences"] == body and "answer" not in again


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ("no json", "no JSON"),
        (GOOD.replace('"release_recency", "concentration"', '"concentration"'), "order"),
        (GOOD.replace("{share} of the signal", "45 percent of the signal"), "digit"),
        (GOOD.replace("({share} of", "({share} or {needed} of"), "blanks"),
        (GOOD.replace('lowers it."', 'lowers it; the project will likely be abandoned."'), ""),
        (GOOD.replace("more people", "the maintainers"), "banned"),
        (GOOD.replace("({share} of the signal; sub-score {sub})", "(sub-score {sub})"), "need"),
    ],
)
def test_a_refused_model_text_falls_back_to_the_template(answer: str, reason: str) -> None:
    e = _flagged()
    got = ep.text(e, ask=lambda s, u: answer, answered_by=lambda: "g1")
    assert got["source"] == "template" and got["sentences"] == ep.template(e)
    assert got["detail"].startswith("model text refused") and reason in got["detail"]


def test_model_errors_fall_back_but_a_cost_is_a_hard_stop() -> None:
    e = _flagged()

    def boom(system: str, user: str) -> str:
        raise TimeoutError("slow")

    got = ep.text(e, ask=boom)
    assert got["source"] == "template" and "TimeoutError" in got["detail"]

    def cost(system: str, user: str) -> str:
        raise WouldCost("402")

    with pytest.raises(WouldCost):
        ep.text(e, ask=cost)
    plain = ep.text(e, skip_reason="no key")
    assert plain["detail"] == "no key" and plain["model"] is None


def _cfg() -> llm_config.LlmConfig:
    return llm_config.LlmConfig.model_validate(
        {
            "providers": {
                "groq": {"base_url": "https://groq.test/v1", "key_env": "GROQ_API_KEY", "host": "g"}
            },
            "chain": [{"provider": "groq", "model": "g1"}],
            "retry_after_max_seconds": 1,
            "timeout_seconds": 5,
            "prompt_guard": {"provider": "groq", "model": "guard", "block_at": 0.5},
            "features": {
                "explain": {"enabled": True, "tokens_per_day": 10000, "requests_per_run": 5}
            },
        }
    )


def test_narrator_uses_the_mocked_chain_for_the_top_decile_within_its_budget(
    tmp_path: Path,
) -> None:
    sent: list[str] = []

    def handle(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content)["messages"][1]["content"])
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": GOOD}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5},
            },
        )

    chain = Chain(
        "explain",
        tmp_path,
        cfg=_cfg(),
        env={"GROQ_API_KEY": "k"},
        http=httpx.Client(transport=httpx.MockTransport(handle)),
        clock=lambda: datetime(2026, 12, 13, tzinfo=UTC),
        interval=lambda host: 0.0,
    )
    ask, who = ep.chain_ask(chain)
    narrator = ep.Narrator(ask, who, chain.fingerprint, budget=1)
    e = _flagged()
    assert narrator(e, "o/r")["source"] == "model" and narrator.models == ["g1"]
    over = narrator({**e, "fragility": e["fragility"]}, "o/other")  # budget used
    assert over["source"] == "template" and "budget" in over["detail"]
    low = narrator({**e, "in_top_decile": False}, "o/low")
    assert low["source"] == "template" and "outside the top decile" in low["detail"]
    assert len(sent) == 1
    # without a key the same narrator is the template
    keyless = ep.Narrator(skip_reason="no language-model key is set")
    assert keyless(e)["source"] == "template"


def _validator(name: str) -> jsonschema.Draft202012Validator:
    schema = json.loads((CONTRACTS_DIR / f"{name}_row.schema.json").read_text("utf-8"))
    return jsonschema.Draft202012Validator(
        schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
    )


def test_pages_and_backtests_carry_explanations_and_v1_rows_still_validate() -> None:
    rng = random.Random(7)
    scores = [{**_score(_comps(rng), rid=i), "criticality_inputs": {}} for i in range(1, 30)]
    live = {"cut": CUT, "scores": scores}
    prev = {"rows": [{**scores[0], "cut": PREV_CUT, "fragility": 1.0}]}
    explained = site.explanations(live, {}, site.previous_scores(prev, CUT), ep.Narrator())
    _, pages = site.radar_and_pages(live, {}, explained)
    envelope.wrap(
        "project_page", site.PAGES_VERSION, pages, produced=PRODUCED, sources=site.SCORE_SOURCES
    )
    assert all(p["explanation"]["text"]["source"] == "template" for p in pages)
    assert pages[0]["explanation"]["movement"]["previous_fragility"] == 1.0
    assert sum(p["explanation"]["in_top_decile"] for p in pages) >= 1
    v = _validator("project_page")
    v1 = {k: val for k, val in pages[0].items() if k != "explanation"}
    assert not list(v.iter_errors(v1))  # backward compatible
    assert list(v.iter_errors({**pages[0], "explanation": {"cut": CUT}}))
    e = ex.explain(scores[0], [s["fragility"] for s in scores], None, "active repositories")
    bt = {
        "id": "x",
        "month": "2026-10",
        "cut": CUT,
        "summary": "s",
        "sources": ["https://example.org/a"],
        "outcome": "miss",
        "points": [
            {
                "cut": CUT,
                "hour_coverage": 1.0,
                "status": "scored",
                "reference_size": 29,
                "leakage_check": "pass",
                "repos": [
                    {
                        "name": "o/r",
                        "repo_id": 1,
                        "status": "scored",
                        "fragility": scores[0]["fragility"],
                        "score": scores[0],
                        "explanation": e,
                    }
                ],
            }
        ],
        "sensitivity": None,
    }
    rows = site.backtest_rows({"incidents": [bt]}, ep.Narrator())
    got = rows[0]["points"][0]["repos"][0]["explanation"]
    assert got["reference"] == "active repositories" and got["text"]["sentences"]
    envelope.wrap(
        "backtest", site.BACKTEST_VERSION, rows, produced=PRODUCED, sources=site.SCORE_SOURCES
    )


def test_cli_explain_with_the_template(tmp_path: Path) -> None:
    rng = random.Random(3)
    scores = [_score(_comps(rng), rid=i) for i in range(1, 12)]
    live = tmp_path / "live.json"
    live.write_text(json.dumps({"cut": CUT, "scores": scores}), "utf-8")
    base = ["score", "explain", "--repo", "4", "--path", str(live), "--root", str(tmp_path)]
    r = CliRunner().invoke(app, [*base, "--template"])
    assert r.exit_code == 0, r.output
    assert "share=" in r.output and "(template; --template)" in r.output
    r = CliRunner().invoke(app, [*base, "--template", "--json"])
    assert r.exit_code == 0 and json.loads(r.output)["explain_version"] == ex.EXPLAIN_VERSION
    r = CliRunner().invoke(app, ["score", "explain", "--path", str(live)])
    assert r.exit_code != 0


def test_config_has_the_explain_feature() -> None:
    f = llm_config.load().feature("explain")
    assert f.enabled and f.requests_per_run >= ep.MAX_MODEL


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("Maintenance work sits with few accounts", "acme alone merges everything", "names"),
        ("Maintenance work sits with few accounts", "The widget code", "names"),
        ("more people reviewing releases lowers it", "it is dead and unsafe", "judgement"),
        ("more people reviewing releases lowers it", "see www.example for help", "link"),
    ],
)
def test_model_sentences_naming_or_judging_are_refused(old: str, new: str, reason: str) -> None:
    e = _flagged()
    answer = GOOD.replace(old, new)
    assert answer != GOOD
    got = ep.text(e, "acme/widget", ask=lambda s, u: answer)
    assert got["source"] == "template" and reason in got["detail"], got["detail"]


def test_movement_never_mixes_score_versions() -> None:
    now = _flagged_score()
    prev = {**now, "cut": PREV_CUT, "score_version": "score_v0"}
    assert ex.movement(now, prev) is None
    assert ex.movement(now, {**prev, "score_version": "score_v1"}) is not None
    e = ex.explain(now, [now["fragility"]], {**prev, "score_version": "score_v1"})
    assert e is not None
    doc = {"rows": [{**now, "score_version": "score_v2", "explanation": e}]}
    carried = site.previous_scores(doc, CUT)[1]
    assert carried["score_version"] == "score_v2"
    assert ex.movement(now, carried) is None  # the page's v1 movement is not mixed into v2


def test_unreadable_cache_is_ignored_and_cache_serves_past_the_budget(tmp_path: Path) -> None:
    e = _flagged()
    sha = ep.input_sha256(ep.facts(e, None), "fp")
    (tmp_path / f"{sha}.json").write_text("{truncated", "utf-8")
    got = ep.text(e, ask=lambda s, u: GOOD, fingerprint="fp", cache_dir=tmp_path)
    assert got["source"] == "model"
    narrator = ep.Narrator(lambda s, u: pytest.fail("asked"), None, "fp", tmp_path, budget=0)
    assert narrator(e)["source"] == "model"  # cached wording, no new request
    other = {**e, "fragility": 99.0}
    left = narrator(other)
    assert left["source"] == "template" and "budget" in left["detail"]


def _flagged_score() -> dict[str, Any]:
    return _score(
        [
            {"name": "concentration", "available": True, "sub": 0.9, "weight": 0.3},
            {"name": "release_recency", "available": True, "sub": 0.5, "weight": 0.1},
        ]
    )
