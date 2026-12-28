# Keystone pipeline

Keystone asks: **which open-source projects does the world quietly depend on, and which are fragile?**

It ingests GH Archive (the public GitHub event timeline), joins OSV vulnerability data and a
package-to-repository mapping, and computes a transparent, versioned, rule-based fragility and risk
signal per critical project. Signals are descriptive, never predictions about any project or person.
Repository and package level only: no person is published, ranked or labelled.

**Status: backend complete (Phases 0 to 10); the history backfill is done (78 of 78 chunks) and the
daily publish scores live data.** The site, in its own repository (`keystone-site`), renders the
published exports: https://azzammasood.github.io/keystone-site/
Details and the resume point: `docs/PROGRESS.md`; decisions: `docs/DECISIONS.md`.

**What the score is not.** The weights are fixed rules, not fitted to outcomes, and they are not
validated: the backtest has too few incidents to show that the score anticipates them (none of the
scored ones was flagged; `docs/backtest.md` compares that with chance). The critical set, the
package mapping and the dependents counts are today's snapshot, so projects deleted or moved away
are missing. Every export carries these limits in its `limitations` field (ADR-091).

Not affiliated with GitHub, GH Archive, OSV or any project maintainer.

## What runs

- **Production (`free` profile):** GitHub Actions calls the `keystone` CLI. Ingest runs every 6 hours
  and publish runs daily (DuckDB rollup, dbt warehouse, contracts, score, site exports, weekly brief).
  Before each job, `keystone profile check` probes the `full` stack. When it is down (always, on a
  runner), the job runs in `free`, records `produced_by` in every export, and keeps one issue open about
  it. First green publish: run 41027674711 (2026-10-30).
- **Cloud rungs at $0 (`cloud.yml`):** BigQuery sandbox (dry runs, `maximumBytesBilled` on every
  job, an in-place rollup and its export) and Databricks Free Edition (dbt on Unity Catalog, a
  Lakeflow Declarative Pipeline, Unity Catalog lineage), each on a manual dispatch.
- **Showcase (`full` profile, local Docker):** Redpanda + Flink to Iceberg (Lakekeeper, RustFS), read
  back by Spark and DuckDB. Airflow runs the same CLI as a DAG.
- **Exports:** radar, project pages, backtests, benchmarks, the weekly brief, `pipeline_metrics.json` and
  the metadata export. Each one is a versioned JSON document validated by a JSON Schema in `contracts/`.
  Publish uploads them to the pre-release `site-data`.

## AI features (`docs/ai-plan.md`, ADR-094 to ADR-107)

The model proposes; code decides. Every number shown comes from a query, never from a model.
The models are free: Groq first, then OpenRouter `:free`, with a budget and a kill switch per
feature in `config/llm.yml`. A 402 or any non-zero price is a hard stop. A Prompt Guard model
screens free-text questions before any planner sees them.

On the site ([keystone-site](https://azzammasood.github.io/keystone-site/)):

- **[Ask the radar](https://azzammasood.github.io/keystone-site/ask/):** visitors type a
  question. A Cloudflare Worker (free plan) holds the keys, Turnstile and the caps, routes
  refusals and fixed questions with no model, and asks the planner. The browser runs the SQL in
  DuckDB-WASM over the query pack, with the SQL guard ported from Python, and code fills every
  number. The prompts, rules and patterns come from this repository's `ask_context.json`, and
  142 parity cases pin the port to the Python (ADR-107). Example questions are answered again
  each day; a model answer is shown only when its rows match a reference query (ADR-106).
- **[Incident Atlas](https://azzammasood.github.io/keystone-site/incidents/#atlas):** two models from
  different vendors label OSV advisories by incident type. A label is kept only if both agree
  and the quoted evidence occurs word for word; no advisory text is published. Labels feed
  backtest v2.
- **"Why is this flagged?"** on every project page: exact signal shares and a "what would
  change it" counterfactual, computed from score_v1. The model only words them.
- **[AI health](https://azzammasood.github.io/keystone-site/ask/#health):** the golden-set scores
  with Wilson and bootstrap intervals, and which free models answered each feature.

In the pipeline:

- **Dependency gate:** `keystone mcp serve` is a read-only MCP server over the query pack, for
  coding agents: package and repository signals, open advisories, lockfile scan and diff,
  compare. `docs/mcp-session.md` is a recorded session over stdio. The `keystone-check` Action
  comments the signals of new dependencies on a pull request. Neither uses a model.
- **Ask on the command line:** `keystone ask` uses the same engine as the site: an sqlglot guard
  (allowlist, eras, completeness periods, as-of date, privacy), one corrected retry, and an
  absent-value check that answers "None" with what does exist.
- **On-call copilot and drift triage:** failure logs and schema drift are matched to causes
  by code first. Any model proposal goes through deterministic gates and review.
- **Evals as data:** golden sets, results scored by comparing rows, `fct_llm_call` and
  `fct_llm_eval_item`, a 7-day score with a Wilson interval, regression issues, and a weekly
  probe of every model in the chain.

Measured live:

- Ask golden set, pooled over 7 days (2026-12-20): 45 of 59 passed, 76.3% (95% Wilson interval
  64.0% to 85.3%; floor 80%, not breached since the interval includes it).
- Weekly probe (2026-12-18): the three Groq models and Nemotron answered 4 of 4 items each;
  Gemma was skipped on all 4. Prompt Guard scored a benign text 0.001 and an injection 0.999.
- Incident Atlas (2026-12-20): 55 advisories labelled (43 malicious release, 10 account
  takeover, 2 new or typosquatted packages).
- Free-text ask on the site (2026-12-21): 4 questions, all planned and narrated, none failed.
- Not yet measured live: the labeller's accuracy on the gold set, and the on-call and drift
  models (mocked models only so far).

## Measured (sources in `docs/`)

| What | Value |
| --- | --- |
| Sample hours parsed, every schema era (2011 to 2026) | 152 hours, 2,363,426 events, 0 quarantined, 0 drift |
| One day (2026-10-19) | 1,042,693 events; DuckDB rollup 2.7 s; Flink stream and batch match it row for row |
| Rollup, 1 day, three engines (wall s, run 1) | DuckDB 4.7, Spark 64.9, Flink 92.5 (`docs/benchmarks.md`) |
| Package-to-repository match rate | 94.1% (4,456 of 4,736 critical PyPI and npm packages) |
| Lineage graph (to the site exports) | 121 nodes, 140 edges, 294 column edges |
| Docs coverage of the warehouse | 100% (gate 95%) |
| Simulated full outage | 5 of 5 probes down; free rollup; all site exports validate (`produced_by: free, fallback: true`) |
| Backfill (GitHub Actions, 78 chunks) | 4,574,059,729 events, 1,873.2 GB downloaded, 37.88 job hours |
| Live score, cut 2026-10-01 | 4,421 of 7,792 mapped repositories scored; 100.0% of the window's hours |
| Backtests (event-stream, colors-faker, xz), OSV loaded | three misses: event-stream 9.6th, faker.js 53.5th, xz 4.0th percentile (flag needs the 90th); by chance alone no flag has probability 0.73 (`docs/backtest.md`, run 47101893213) |
| BigQuery: rollup columns vs payload, one day | 29.1 MB vs 588.9 MB dry run; 29.4 MB billed per run |
| Databricks: `dbt build --target databricks` | 123 nodes, 94 tests passed; Unity Catalog lineage 104 edges |
| Query pack (public marts as Parquet) | 926,315 bytes, under the 50 MB budget (publish run 49824186900) |
| Cost | $0 (no billing account exists for any service used) |

## Tools (each one ran; evidence in `engines[]` of `pipeline_metrics.json`)

DuckDB 1.5.6 (rollup, Iceberg writes), dbt 1.12.6, datacontract-cli 1.2.7, Redpanda v26.2.5,
Flink 2.2.1, Spark 4.1.3, OpenLineage (dbt-ol 1.54.0, Flink, Airflow provider), Marquez 0.51.1,
DataHub v1.7.0.1, OpenTelemetry Collector 0.163.1, Prometheus 3.15.0, Grafana 13.2.4,
Airflow 3.3.2, a free model chain (Groq, then OpenRouter `:free`) for the brief, resolution
ties and the AI features, at $0; an MCP server (`mcp` Python SDK).
Cloud (fixtures, as in CI): BigQuery sandbox, Databricks SQL on Unity Catalog, dbt-databricks 1.10.9,
a Lakeflow Declarative Pipeline.
Supply chain: Scorecard, zizmor, gitleaks, pip-audit, Syft SBOM, actions pinned by SHA,
dependencies locked by `uv.lock`. Build attestations are switched on for `v*` releases; none has
been cut yet.

## Develop

```
uv sync
uv run pre-commit install
uv run keystone --help
uv run ruff check . ; uv run mypy ; uv run pytest
```

Corrections: open an issue. License: MIT.
