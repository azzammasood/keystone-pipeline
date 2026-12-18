"""Prepared answers (ADR-106): the model's answer is published only when its rows cover the
reference's; otherwise the reference result is, marked as such."""

import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from keystone.ask import engine, evalset, prepared, semantic
from keystone.paths import CONTRACTS_DIR


class FixedPlanner:
    def __init__(self, sql: dict[str, str]) -> None:
        self.sql = sql

    def plan(
        self, question: str, layer: semantic.Layer, feedback: str | None
    ) -> tuple[engine.Plan | None, list[engine.Step]]:
        step = engine.Step("planner", "ok", "groq", "test/model", 100, 5)
        return engine.Plan("sql", self.sql[question], ""), [step]


@pytest.fixture(scope="module")
def pack(tmp_path_factory: pytest.TempPathFactory) -> engine.Pack:
    return engine.Pack.open(evalset.build_fixture_pack(tmp_path_factory.mktemp("pack")))


def _run(pack: engine.Pack, ex: prepared.Example, sql: str = "") -> dict[str, Any]:
    planner = FixedPlanner({ex.question: sql})
    return prepared.prepare_one(ex, pack, planner, engine.NoNarrator(), engine.NoScreener())


def _valid(row: dict[str, Any]) -> None:
    schema = json.loads((CONTRACTS_DIR / "ask_prepared_row.schema.json").read_text("utf-8"))
    jsonschema.validate(row, schema)


Q = "How many packages does each ecosystem have?"
REF = "SELECT ecosystem, COUNT(*) FROM dim_package GROUP BY ecosystem"


def test_matching_model_answer_is_published_as_the_model(pack: engine.Pack) -> None:
    ex = prepared.Example("p01", Q, "answer", REF)
    row = _run(pack, ex, "SELECT ecosystem, COUNT(*) AS n FROM dim_package GROUP BY ecosystem")
    assert row["source"] == "model" and row["verified"] and row["model"] == "test/model"
    assert row["row_count"] == len(row["rows"]) > 0
    _valid(row)


def test_mismatched_model_answer_falls_back_to_the_reference(pack: engine.Pack) -> None:
    ex = prepared.Example("p01", Q, "answer", REF)
    row = _run(pack, ex, "SELECT ecosystem FROM dim_package LIMIT 1")
    assert row["source"] == "reference" and not row["verified"] and row["model"] is None
    assert row["sql"] == REF and row["text"] == engine.template_text(row["columns"], row["rows"])
    _valid(row)


def test_refusal_is_published_only_when_refused(pack: engine.Pack) -> None:
    refused = _run(pack, prepared.Example("p06", "Will left-pad be abandoned?", "refuse", None))
    assert refused["source"] == "refusal" and refused["verified"] and refused["rows"] == []
    _valid(refused)
    answered = _run(pack, prepared.Example("p08", Q, "refuse", None), REF)
    assert answered["source"] == "none" and not answered["verified"]
    _valid(answered)


def test_failing_reference_publishes_nothing(pack: engine.Pack) -> None:
    ex = prepared.Example("p09", Q, "answer", "SELECT nope FROM dim_package")
    row = _run(pack, ex, REF)
    assert row["source"] == "none" and row["rows"] == [] and row["sql"] == ""
    _valid(row)


def test_status_counts() -> None:
    rows = [{"source": "model"}, {"source": "reference"}, {"source": "none"}]
    assert prepared.status(rows) == (
        "partial data",
        "2 of 3 questions answered; 1 by the model's checked query",
    )


def test_examples_file_loads_and_references_use_known_tables() -> None:
    examples = prepared.load()
    assert {e.expect for e in examples} == {"answer", "refuse"}
    layer_tables = {"radar", "dim_package", "fct_vuln", "dim_repo", "bridge_package_repo"}
    for e in examples:
        if e.reference_sql:
            assert any(t in e.reference_sql for t in layer_tables), e.id


def test_load_rejects_answer_without_reference(tmp_path: Path) -> None:
    f = tmp_path / "x.yml"
    f.write_text("items:\n  - {id: p01, question: q, expect: answer}\n", "utf-8")
    with pytest.raises(ValueError, match="reference_sql"):
        prepared.load(f)


class Unavailable:
    def plan(
        self, question: str, layer: semantic.Layer, feedback: str | None
    ) -> tuple[engine.Plan | None, list[engine.Step]]:
        return None, [engine.Step("planner", "unavailable", detail="ask: 30 requests this run")]


def test_unavailable_model_records_why(pack: engine.Pack) -> None:
    ex = prepared.Example("p01", Q, "answer", REF)
    row = prepared.prepare_one(ex, pack, Unavailable(), engine.NoNarrator(), engine.NoScreener())
    assert row["status"] == "unavailable" and row["source"] == "reference"
    assert row["reason"] == "ask: 30 requests this run"
    _valid(row)
