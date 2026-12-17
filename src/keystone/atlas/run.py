"""Candidates, advisory records and labelling runs (F2, ADR-096).

- **Candidates** come from the warehouse, chosen by code: OSV `MAL-*` records and advisories
  any of whose packages map to a repository (`map_package_repo`, accepted or auto_exact), not
  withdrawn. Mapped ones go first (backtest v2 can use them), malicious records first among
  those, newest first. An advisory already decided under the same prompt version and OSV
  `modified` time is not asked again.
- **Records** are read one by one from the OSV bucket (`<ecosystem>/<id>.json`, the polite
  client) or from local OSV zips. Only summary and details are read, and only to label: the
  text is never written anywhere.
- **Labelling**: the shared chain answers once; a second chain without the model that answered
  answers again; `label.decide` keeps the label only when both agree. A run stops cleanly when
  the chain is out of budget or no model answers, keeping the rows written so far.
"""

import asyncio
import hashlib
import zipfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import duckdb
import pyarrow.parquet as pq

from keystone import jsonio
from keystone.atlas import label as lb
from keystone.llm.chain import Chain, Completion, Exhausted, OverBudget
from keystone.llm.prompt import data_block
from keystone.parsers.models import Utc, _Row
from keystone.parsers.osv import parse_ts
from keystone.parsers.parquet import arrow_schema, write_rows

FEATURE = "incident_label"
MAPPED_STATUSES = ("accepted", "auto_exact")  # as keystone.score.signals


class IncidentLabelRow(_Row):
    source_file: str  # the record's URL or `zip!member`
    source_sha256: str  # of the record's bytes
    fetched_at: Utc
    vuln_id: str
    advisory_modified_at: Utc
    text_sha256: str  # of the text the model saw; the span offsets refer to it
    text_chars: int
    outcome: Literal["labelled", "unlabelled"]
    reason: str  # label.Reason
    incident_class: str | None
    model: str
    second_model: str
    first_class: str | None  # each model's answered class, for agreement statistics
    second_class: str | None
    prompt_version: str
    span_start: int | None
    span_end: int | None
    labelled_at: Utc


LABEL_SCHEMA = arrow_schema(IncidentLabelRow)


def labels_dir(root: Path) -> Path:
    return root / "silver" / "atlas" / "incident_labels"


def ensure_labels(root: Path) -> None:
    """A zero-row file so the warehouse can read the labels before the labeller ever ran."""
    dest = labels_dir(root) / "_empty.parquet"
    if not dest.exists():
        write_rows([], LABEL_SCHEMA, dest)


def read_labels(root: Path) -> list[dict[str, Any]]:
    files = sorted(labels_dir(root).glob("*.parquet"))
    rows: list[dict[str, Any]] = []
    for f in files:
        rows.extend(pq.read_table(f).to_pylist())
    return rows


def decided(root: Path) -> set[tuple[str, str, datetime]]:
    """(vuln_id, prompt version, OSV modified) of every decision on file."""
    return {
        (r["vuln_id"], r["prompt_version"], r["advisory_modified_at"].astimezone(UTC))
        for r in read_labels(root)
    }


class UnusableRecord(ValueError):
    """An OSV record without a readable modified time or text: skipped before any request."""


# Room for a reasoning model to think before its JSON: at 600, Nemotron answered with empty
# content in publish run 50006892650 (ADR-105). Free either way; the budget counts it.
MAX_TOKENS = 2000


class NoSecondModel(RuntimeError):
    """The chain has no model of another family to answer independently."""


def family(model: str) -> str:
    """The model's vendor (`openai/gpt-oss-20b` -> `openai`): two answers from one vendor's
    models are not treated as independent."""
    return model.removesuffix(":free").split("/", 1)[0].lower()


@dataclass(frozen=True)
class Candidate:
    vuln_id: str
    ecosystem: str
    modified_at: datetime | None
    mapped: bool
    malicious: bool


CANDIDATES_SQL = """
SELECT v.vuln_id, MIN(v.ecosystem) AS ecosystem, MAX(v.modified_at) AS modified_at,
       BOOL_OR(m.repo_id IS NOT NULL) AS mapped,
       BOOL_OR(COALESCE(v.is_malicious, false) OR v.vuln_id LIKE 'MAL-%') AS malicious,
       MAX(v.published_at) AS published_at
FROM w.marts.fct_vuln AS v
LEFT JOIN w.marts.map_package_repo AS m
  ON m.package_key = v.package_key AND m.repo_id IS NOT NULL AND m.status IN ({statuses})
WHERE v.withdrawn_at IS NULL
GROUP BY v.vuln_id
HAVING BOOL_OR(m.repo_id IS NOT NULL) OR BOOL_OR(COALESCE(v.is_malicious, false))
    OR v.vuln_id LIKE 'MAL-%'
ORDER BY mapped DESC, malicious DESC, published_at DESC NULLS LAST, v.vuln_id
"""


def candidates(warehouse: Path) -> list[Candidate]:
    statuses = ", ".join(f"'{s}'" for s in MAPPED_STATUSES)
    with duckdb.connect() as con:
        con.execute("SET TimeZone = 'UTC'")
        con.execute(f"ATTACH '{warehouse.as_posix()}' AS w (READ_ONLY)")
        rows = con.execute(CANDIDATES_SQL.format(statuses=statuses)).fetchall()
    return [
        Candidate(
            str(r[0]),
            str(r[1]),
            r[2].astimezone(UTC) if r[2] is not None else None,
            bool(r[3]),
            bool(r[4]),
        )
        for r in rows
    ]


@dataclass(frozen=True)
class Record:
    vuln_id: str
    data: dict[str, Any]
    source_file: str
    source_sha256: str
    fetched_at: datetime


def _record(vuln_id: str, raw: bytes, source: str, at: datetime) -> Record | None:
    try:
        data = jsonio.loads(raw)  # third-party input: strict (ADR-102)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("id") != vuln_id:
        return None
    return Record(vuln_id, data, source, hashlib.sha256(raw).hexdigest(), at)


def zip_records(zips: Iterable[Path], wanted: set[str]) -> dict[str, Record]:
    """Records of `wanted` ids from local OSV `all.zip` files (members `<id>.json`)."""
    out: dict[str, Record] = {}
    at = datetime.now(UTC)
    for path in zips:
        with zipfile.ZipFile(path) as archive:
            for member in archive.namelist():
                vid = member.rsplit("/", 1)[-1].removesuffix(".json")
                if vid in wanted and vid not in out:
                    rec = _record(vid, archive.read(member), f"{path.name}!{member}", at)
                    if rec is not None:
                        out[vid] = rec
    return out


async def _fetch(pairs: Sequence[tuple[str, str]], base_url: str) -> dict[str, Record]:
    from urllib.parse import quote

    from keystone.fetch.client import FetchError, PoliteClient
    from keystone.policy import load_policy

    out: dict[str, Record] = {}
    async with PoliteClient(load_policy(), timeout_seconds=60) as client:
        for vid, eco in pairs:
            url = f"{base_url.rstrip('/')}/{quote(eco, safe='')}/{quote(vid, safe='')}.json"
            try:
                async with client.request("GET", url) as resp:
                    if resp.status_code != 200:
                        continue  # not in the bucket under that ecosystem: skipped, not guessed
                    raw = await resp.aread()
            except FetchError:
                continue
            rec = _record(vid, raw, url, datetime.now(UTC))
            if rec is not None:
                out[vid] = rec
    return out


def bucket_records(pairs: Sequence[tuple[str, str]]) -> dict[str, Record]:
    """Records of (vuln_id, ecosystem) pairs from the OSV bucket, politely, one at a time."""
    from keystone.sources import load_sources

    return asyncio.run(_fetch(pairs, load_sources().osv.base_url))


@dataclass
class Labeller:
    """Two independent answers per advisory along the shared chain (feature `incident_label`)."""

    chain: Chain
    clock: Callable[[], datetime] = field(default_factory=lambda: lambda: datetime.now(UTC))

    def _second(self, first_model: str) -> Chain:
        """The same chain without `first_model`'s family (its vendor), sharing budgets, pacing
        and checked prices, so the second answer is independent of the first."""
        c = self.chain
        rest = [link for link in c.cfg.chain if family(link.model) != family(first_model)]
        if not rest:
            raise NoSecondModel(f"no model of another family than {first_model} in the chain")
        other = Chain(
            c.feature,
            c.root,
            cfg=c.cfg.model_copy(update={"chain": rest}),
            env=c.env,
            http=c._http,
            sleep=c.sleep,
            clock=c.clock,
            interval=c.interval,
        )
        other.requests = c.requests
        other._next = c._next
        other._free_checked = c._free_checked
        other._listing_failed = c._listing_failed
        return other

    def ask(self, vuln_id: str, text: str) -> tuple[Completion, Completion]:
        """Raises Exhausted or OverBudget (the run stops); WouldCost propagates (hard stop)."""
        user = data_block({"advisory_id": vuln_id, "text": text}, "advisory")
        schema = lb.answer_schema()
        first = self.chain.complete(lb.SYSTEM, user, json_schema=schema, max_tokens=MAX_TOKENS)
        second_chain = self._second(first.model)
        try:
            second = second_chain.complete(
                lb.SYSTEM, user, json_schema=schema, max_tokens=MAX_TOKENS
            )
        finally:
            self.chain.requests = second_chain.requests
        return first, second

    def label(self, rec: Record) -> IncidentLabelRow:
        try:  # checked before any request: a record without it is skipped, not paid for
            modified = parse_ts(rec.data.get("modified"))
        except ValueError:
            modified = None
        if modified is None:
            raise UnusableRecord(f"{rec.vuln_id}: record has no readable modified time")
        text = lb.advisory_text(rec.data)
        if not text:
            raise UnusableRecord(f"{rec.vuln_id}: record has no summary or details")
        first, second = self.ask(rec.vuln_id, text)
        d = lb.decide(
            lb.check(first.text, text, first.model), lb.check(second.text, text, second.model)
        )
        span = d.span
        return IncidentLabelRow(
            source_file=rec.source_file,
            source_sha256=rec.source_sha256,
            fetched_at=rec.fetched_at,
            vuln_id=rec.vuln_id,
            advisory_modified_at=modified,
            text_sha256=lb.text_sha256(text),
            text_chars=len(text),
            outcome="labelled" if d.label else "unlabelled",
            reason=d.reason,
            incident_class=d.label,
            model=first.model,
            second_model=second.model,
            first_class=d.first.raw_class,
            second_class=d.second.raw_class,
            prompt_version=lb.PROMPT_VERSION,
            span_start=span[0] if span else None,
            span_end=span[1] if span else None,
            labelled_at=self.clock(),
        )


@dataclass
class RunResult:
    rows: list[IncidentLabelRow] = field(default_factory=list)
    skipped_no_record: list[str] = field(default_factory=list)
    stopped: str | None = None  # why the run ended early (budget, no model answered)
    dest: Path | None = None


def label_records(
    labeller: Labeller, records: Sequence[Record], root: Path, stamp: str
) -> RunResult:
    """Label `records` in order; rows are written even when the run stops early."""
    res = RunResult()
    for rec in records:
        try:
            res.rows.append(labeller.label(rec))
        except OverBudget as exc:
            res.stopped = f"budget: {exc}"
            break
        except Exhausted as exc:
            res.stopped = f"no model answered: {exc}" if exc.configured else "no key set"
            break
        except NoSecondModel as exc:
            res.stopped = str(exc)
            break
        except UnusableRecord:
            res.skipped_no_record.append(rec.vuln_id)
    if res.rows:
        res.dest = labels_dir(root) / f"labels-{stamp}.parquet"
        write_rows(res.rows, LABEL_SCHEMA, res.dest)
    return res


def pending(cands: Sequence[Candidate], done: set[tuple[str, str, datetime]]) -> list[Candidate]:
    """Candidates without a decision under this prompt version on a record at least as new as
    the warehouse's (the bucket can be ahead of the warehouse: that decision still counts)."""
    latest: dict[str, datetime] = {}
    for vid, version, modified in done:
        if version == lb.PROMPT_VERSION and (vid not in latest or modified > latest[vid]):
            latest[vid] = modified
    return [
        c
        for c in cands
        if c.vuln_id not in latest
        or (c.modified_at is not None and c.modified_at > latest[c.vuln_id])
    ]
