"""The ask golden set as an F7 suite (ADR-097, ADR-101): `keystone eval run --suite ask` runs
offline with a mocked chain that answers with the recorded plans, and all-429 items are skipped."""

import json
import re
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pytest
from typer.testing import CliRunner

from keystone.ask import evalset
from keystone.cli import app
from keystone.evals import cli as eval_cli
from keystone.evals.runner import eval_items_dir
from keystone.llm import config as llm_config
from keystone.llm.chain import Chain

KEYS = {"GROQ_API_KEY": "g"}


def _cfg() -> llm_config.LlmConfig:
    return llm_config.LlmConfig.model_validate(
        {
            "providers": {
                "groq": {
                    "base_url": "https://groq.test/v1",
                    "key_env": "GROQ_API_KEY",
                    "host": "groq",
                }
            },
            "chain": [{"provider": "groq", "model": "g1"}],
            "retry_after_max_seconds": 1,
            "timeout_seconds": 5,
            "prompt_guard": {"provider": "groq", "model": "guard", "block_at": 0.5},
            "features": {
                "eval": {"enabled": True, "tokens_per_day": 10**6, "requests_per_run": 1000}
            },
        }
    )


def _recorded(req: httpx.Request) -> httpx.Response:
    """The planner model, replayed: the recorded plan for the question in the data block
    (the retry's plan when the block carries feedback)."""
    plans = evalset.load_plans(evalset.FIXTURE / "plans.yml", evalset.load_golden())
    user = json.loads(req.content)["messages"][-1]["content"]
    doc = json.loads(re.search(r"<data>\n(.*)\n</data>", user, re.DOTALL).group(1))  # type: ignore[union-attr]
    got = plans.get(doc["question"].strip()) or [
        {"action": "refuse", "sql": "", "reason": "no recorded plan"}
    ]
    plan = got[min(1 if "feedback" in doc else 0, len(got) - 1)]
    content = json.dumps({"action": plan["action"], "sql": plan.get("sql") or "", "reason": ""})
    usage = {"prompt_tokens": 3, "completion_tokens": 2}
    return httpx.Response(
        200, json={"choices": [{"message": {"content": content}}], "usage": usage}
    )


def _limited(req: httpx.Request) -> httpx.Response:
    return httpx.Response(429, headers={"retry-after": "3600"})


def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[dict[str, Any]]:
    def chain(feature: str, root: Path) -> Chain:
        return Chain(
            feature,
            root,
            cfg=_cfg(),
            env=KEYS,
            http=httpx.Client(transport=httpx.MockTransport(handler)),
            sleep=lambda s: None,
            interval=lambda host: 0.0,
        )

    monkeypatch.setattr(eval_cli, "Chain", chain)
    got = CliRunner().invoke(app, ["eval", "run", "--suite", "ask", "--root", str(tmp_path)])
    assert got.exit_code == 0, got.output
    files = [p for p in eval_items_dir(tmp_path).glob("*.parquet") if p.name != "_empty.parquet"]
    assert len(files) == 1
    rel = duckdb.execute("SELECT * FROM read_parquet(?)", [str(files[0])])
    cols = [d[0] for d in rel.description or []]
    return [dict(zip(cols, r, strict=True)) for r in rel.fetchall()]


def test_eval_run_ask_offline_with_recorded_plans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = _run(tmp_path, monkeypatch, _recorded)
    items = evalset.load_golden()
    assert len(rows) == sum(len(i.phrasings) for i in items)
    failed = [(r["item_id"], r["variant"], r["detail"]) for r in rows if r["status"] != "pass"]
    assert failed == []
    by_item = {r["item_id"]: r for r in rows if r["variant"] == 0}
    assert by_item["a01"]["calls"] == 0  # router template: no model call
    assert by_item["a03"]["calls"] == 1 and by_item["a03"]["model"] == "g1"
    assert by_item["a17"]["calls"] == 2  # the era guard's one corrected retry


def test_rate_limited_items_are_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _run(tmp_path, monkeypatch, _limited)
    statuses = {(r["item_id"], r["status"]) for r in rows if r["variant"] == 0}
    assert ("a03", "skipped") in statuses  # the planner was asked and every call got 429
    assert ("j01", "skipped") in statuses
    # router and template items never reach a model, so they still pass
    assert ("r01", "pass") in statuses and ("b01", "pass") in statuses
    assert ("a01", "pass") in statuses
    assert all(r["status"] in ("pass", "skipped") for r in rows)
