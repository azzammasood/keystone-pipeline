"""The ask context and parity cases the site's ports are pinned to (ADR-107)."""

import json
from pathlib import Path

import jsonschema

from keystone.ask import router, web
from keystone.paths import CONTRACTS_DIR


def test_parity_file_is_current(tmp_path: Path) -> None:
    """Regenerate with `uv run python -m keystone.ask.web parity` after changing the ask code."""
    fresh = json.loads(json.dumps(web.parity(tmp_path), sort_keys=True, default=str))
    committed = json.loads(web.PARITY.read_text("utf-8"))
    for key in ("context", "router", "guard", "fill"):
        assert fresh[key] == committed[key], f"{key} differs: regenerate {web.PARITY.name}"


def test_context_validates_and_covers_every_rule(tmp_path: Path) -> None:
    doc = json.loads(web.PARITY.read_text("utf-8"))
    ctx = doc["context"]
    schema = json.loads((CONTRACTS_DIR / "ask_context_row.schema.json").read_text("utf-8"))
    jsonschema.validate(ctx, schema)
    assert len(ctx["router"]["injection"]) == len(router.INJECTION)
    assert set(ctx["router"]["messages"]) == {"injection", "people", "prediction", "absent"}
    assert all("(?P<" not in p for p in [ctx["router"]["package"], ctx["prose"]["blank"]])


def test_parity_covers_each_verdict() -> None:
    doc = json.loads(web.PARITY.read_text("utf-8"))
    kinds = {g.get("kind") for g in doc["guard"] if not g["ok"]}
    assert {"allowlist", "read_only", "era", "period", "as_of", "function", "star"} <= kinds
    assert {r["status"] for r in doc["router"]} == {"pass", "refuse", "template", "block"}
    assert any(f["filled"] for f in doc["fill"]) and any(not f["filled"] for f in doc["fill"])
