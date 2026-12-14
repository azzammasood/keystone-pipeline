"""The call ledger as Parquet (ADR-101): `<root>/llm/calls/<day>.jsonl` ->
`<root>/silver/llm/calls/<prefix><day>.parquet`, for the dbt mart `fct_llm_call`.

One Parquet file per ledger day, rewritten on every run (idempotent). The ledger holds no
prompt or answer, so neither does the table: feature, provider, model, outcome, tokens,
latency and the input hash. A line that does not parse goes to quarantine with a reason;
nothing is guessed. `prefix` keeps two writers apart: the eval workflow lands its own ledger
as `eval-<day>` next to the publish run's `<day>`.
"""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from keystone.llm.ledger import Attempt
from keystone.parsers.models import Sha256, Utc, _Row
from keystone.parsers.parquet import arrow_schema, write_rows


class LlmCallRow(_Row):
    called_at: Utc
    feature: str
    provider: str
    model: str
    outcome: str
    status: int | None
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    input_sha256: Sha256
    ledger: str  # main (the publish run) or eval (the eval workflow's own ledger)
    source_file: str
    source_sha256: Sha256
    source_line: int
    fetched_at: Utc


class LlmCallQuarantineRow(_Row):
    source_file: str
    source_sha256: Sha256
    source_line: int
    reason: str
    fetched_at: Utc


CALL_SCHEMA = arrow_schema(LlmCallRow)
CALL_QUARANTINE_SCHEMA = arrow_schema(LlmCallQuarantineRow)


def calls_dir(root: Path) -> Path:
    return root / "silver" / "llm" / "calls"


def quarantine_dir(root: Path) -> Path:
    return root / "quarantine" / "llm" / "calls"


def ensure_calls(root: Path) -> None:
    """A zero-row file so the warehouse reads the table before any call was made."""
    dest = calls_dir(root) / "_empty.parquet"
    if not dest.exists():
        write_rows([], CALL_SCHEMA, dest)


def ensure_llm_tables(root: Path) -> None:
    """Both F7 sources exist (zero-row files) before the warehouse reads them."""
    from keystone.evals.runner import ensure_eval_items

    ensure_calls(root)
    ensure_eval_items(root)


def _row(line: str, n: int, rel: str, sha: str, now: datetime, ledger: str) -> LlmCallRow:
    a = Attempt(**json.loads(line))
    at = datetime.fromisoformat(a.at)
    if at.tzinfo is None:
        raise ValueError("timestamp without an offset")
    return LlmCallRow(
        called_at=at.astimezone(UTC),
        feature=a.feature,
        provider=a.provider,
        model=a.model,
        outcome=a.outcome,
        status=a.status,
        prompt_tokens=int(a.prompt_tokens),
        completion_tokens=int(a.completion_tokens),
        latency_ms=int(a.latency_ms),
        input_sha256=a.input_sha256,
        ledger=ledger,
        source_file=rel,
        source_sha256=sha,
        source_line=n,
        fetched_at=now,
    )


def land_calls(root: Path, prefix: str = "", now: datetime | None = None) -> tuple[int, int]:
    """(rows landed, lines quarantined) over every ledger day under `root`."""
    now = now or datetime.now(UTC)
    ensure_calls(root)
    landed = bad = 0
    for path in sorted((root / "llm" / "calls").glob("*.jsonl")):
        raw = path.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        rel = path.relative_to(root).as_posix()
        rows: list[LlmCallRow] = []
        quarantined: list[LlmCallQuarantineRow] = []
        for n, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
            if not line.strip():
                continue
            try:
                rows.append(_row(line, n, rel, sha, now, prefix.rstrip("-_") or "main"))
            except (ValueError, TypeError, ValidationError) as exc:
                reason = f"{type(exc).__name__}: {str(exc).splitlines()[0][:160]}"
                quarantined.append(
                    LlmCallQuarantineRow(
                        source_file=rel,
                        source_sha256=sha,
                        source_line=n,
                        reason=reason,
                        fetched_at=now,
                    )
                )
        write_rows(rows, CALL_SCHEMA, calls_dir(root) / f"{prefix}{path.stem}.parquet")
        q = quarantine_dir(root) / f"{prefix}{path.stem}.parquet"
        if quarantined:
            write_rows(quarantined, CALL_QUARANTINE_SCHEMA, q)
        elif q.exists():
            q.unlink()
        landed += len(rows)
        bad += len(quarantined)
    return landed, bad
