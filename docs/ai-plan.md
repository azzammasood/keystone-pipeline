# AI features for Keystone: plan (draft 2, 2026-12-13)

Status (2026-12-17): rungs 1 to 6 are built, merged and running on schedule.
- Step 1 is #31 (ADR-094). The features are F1 #35 (ADR-095), F2 #38 and #42 (ADR-096),
  F3 #33 and #40 (ADR-097), F4 #32 (ADR-098), F5 #34 (ADR-099), F6 #36 (ADR-100) and F7 #37
  and #39 (ADR-101).
- Fixes after the first live runs: orjson removed (ADR-102), live-fair ask scoring
  #45 and #46 (ADR-103), and the month-rows guard with a live Prompt Guard check #47 (ADR-104).
- The F2 gold set holds 53 advisories, confirmed 2026-12-17 (by Claude at the owner's request).
- Rung 7's static parts are live (2026-12-18, ADR-106): `/ask`, `/atlas`, `/health` and the
  project-page explainer on `keystone-site` (live since 2026-10; an earlier draft wrongly said
  the site did not exist yet). The static parts
  (`/health` from `eval_health.json`, the Incident Atlas on Backtests, the explainer on project
  pages, prepared answers) need no new service. Free-text ask needs the Cloudflare Worker, and
  so a free Cloudflare account, which only the owner can create.

Goal: AI features that do real work on Keystone's data, that tutorial projects don't have, and
that show 2027 data-engineering + AI skills. That means agents calling governed data (MCP),
LLMs as labelers inside the pipeline with measured agreement, evals and LLM traces as data
products, and AI on-call for the pipeline itself.

## Ground rules
- Code before models; the model proposes and code decides; every number comes from a query.
- $0: one Groq free account as the main provider, OpenRouter `:free` as the fallback, with the
  priced-zero checks from `resolve.chooser`. Never several accounts on one provider.
- Wording: "signals", never predictions. Repository and package level only: no people in
  prompts, outputs or labels. No actor keys or `repo_actor_month` anywhere near a model.
- Era and point-in-time rules apply to AI outputs exactly as they do to metrics.
- **Tool credibility:** every AI feature reports evidence in `pipeline_metrics.json` under
  `ai[]` (feature, model, runs, tokens, latest eval score), the same as `engines[]`. A feature
  without evidence is not named in the README.
- Each feature has a kill switch in `config/llm.yml` and a template fallback, so the daily
  publish never depends on a model being up.
- Corrections path covers AI output: every generated text links to its inputs, model and
  prompt version, and the envelope's existing `corrections` link (this repo's issues) can
  have it suppressed.

Already shipped, to be moved onto the shared base rather than redone: the LLM repo chooser
(Phase 7, `resolve/chooser.py`) and the weekly brief with per-sentence number attribution
(`narrate/brief.py`, ADR-061/093).

## Gaps in draft 1 (fixed here)
| Gap | Fix |
| --- | --- |
| No published data to query: the site doesn't exist and the marts live inside the Actions warehouse | A2 **query pack**: public marts as small Parquet in a release asset, under a size budget |
| Semantic layer hand-written, so it would drift from dbt docs | Generated from `metadata/catalog.json` + `glossary.json`; CI fails when they disagree |
| Text-to-SQL ignored eras (`metric_maint_v1` vs `v2`) and point-in-time | Era guard and as-of rules in the SQL guard (F3) |
| Repo and package names are attacker-controlled text: data-borne prompt injection | Data values only ever reach a model as quoted JSON fields; golden items with hostile repo names |
| Self-healing premise was wrong: drift detection already fails loudly and `learn-drift` learns additions without a model | F6 is now drift *triage*: the model classifies findings and drafts the change; code gates it |
| The plan didn't address Keystone's biggest weakness: the backtest has 3 hand-picked incidents, all missed | F2 Incident Atlas: model-labelled OSV incidents for a systematic, larger backtest |
| Groq model ids and quotas taken from the Roshni brief on trust | Checked against Groq's model list and limits at build time; config only, nothing hard-coded |
| No feature-level evidence, kill switch or corrections path | Ground rules above |
| `compare_alternatives` would have meant suggesting alternative packages (an unreviewed claim) | Compares only packages the caller names |

## Shared base
**A1. `src/keystone/llm/` + `config/llm.yml`**
- The OpenAI-compatible chain: Groq first, then OpenRouter `:free`. Temperature 0, JSON mode.
  On HTTP 429, retry once if Retry-After is short, otherwise move to the next model; transport
  errors also move on. Every attempt is recorded (model, outcome, tokens, latency).
- Prompt Guard 2 screen on any user-typed text. Token budget per feature per day; cache by
  (model, prompt version, input hash).
- Shared checks: number attribution and banned wording come out of `narrate/brief.py` into
  `llm/prose.py`; a `quote()` helper that passes data as JSON fields, never inside instructions.
- Each attempt is a ledger line and OTel gauges with GenAI attribute names (not spans: the
  collector has no trace pipeline, ADR-094). Answers per feature go into
  `pipeline_metrics.json` as `ai[]`; a Grafana panel can follow from the gauges.

**A2. Query pack (`keystone export querypack`)**
- Parquet of the public marts and metrics (`dim_repo`, `dim_package`, `bridge_package_repo`,
  `fct_vuln`, `fct_repo_day`, the `metric_*` models, the latest score rows), each with an ODCS
  contract and a row-count and checksum manifest.
- Budget: under 50 MB, measured. If it is over, it gets monthly grain or the scored repos only,
  and that choice gets an ADR.
- Published as a release asset by `publish.yml`. The CLI, the MCP server and later the browser
  (DuckDB-WASM) all read the same pack.

## Features, ranked by portfolio value per effort

### F1. Dependency gate: an MCP server and a GitHub Action (no model inside)
Coding agents add dependencies all day. Keystone answers "what do the signals say about this
package?" for them and for pull requests.
- **MCP server** (`keystone mcp serve`, stdio, reading the query pack) with these tools:
  - `package_signals(ecosystem, name)` and `repo_signals(repo)`: components, reasons,
    percentile, as-of date and era notes;
  - `open_vulns(package)`;
  - `scan_lockfile(text)`: requirements.txt, poetry.lock, package-lock.json, pnpm-lock.yaml and
    go.sum, parsed by code;
  - `diff_lockfiles(old, new)`: only the added or changed dependencies;
  - `compare(packages)`: only packages the caller names.

  It also offers resources (the semantic layer, the limitations text) so the calling agent
  quotes Keystone's own caveats. The agent is the model; the server returns rows only. It runs
  locally over a downloaded pack, so a scanned lockfile never leaves the machine.
- **GitHub Action** (`keystone-check`, composite, $0): on a PR that changes a lockfile, it
  comments a table of signals for new dependencies only. `.keystone.yml` holds the policy as
  code (e.g. warn when fragility is at or above the 90th percentile, or on open critical
  vulns), checked by code. Comments say "signals", link the method page, and never block by
  default.
- Evidence: an MCP conformance test in CI, and a recorded agent session on fixtures. The Action
  runs on this repo's own lockfiles (`uv.lock`) in CI.
- Owner stop: publishing the Action to the Marketplace or a separate repo.

### F2. Incident Atlas: LLM-labelled incidents for an honest, larger backtest
Today's backtest is 3 famous incidents chosen after the fact, with 0 flagged. A model can turn
OSV into a systematic incident set, which is the most useful thing AI can do for this project.
- **Candidates:** code selects OSV `MAL-*` records and advisories whose packages map to a
  repository.
- **Labels:** the model picks a class from a fixed enum:
  - account takeover
  - maintainer handover
  - protestware
  - malicious release from a legitimate repo
  - typosquat or new package (no legitimate repo, so excluded from the backtest)
  - ordinary vulnerability
  - unclear

  Each label comes with an evidence span from the advisory text.
- **Code decides:** the span must occur verbatim in the advisory, package and dates come from
  OSV fields (never the model), and `unclear` or a failed check means the advisory is not
  labelled. Two chain models label independently; disagreement means unlabelled.
- **Quality, measured:**
  - a hand-labelled gold set of about 50 advisories (drafted during the build, confirmed by the
    owner, sources linked);
  - per-class precision and recall, Cohen's kappa between the two models, and the abstain rate;
  - all of it published, including when it is poor.
- **Output:** the `fct_incident_label` mart holds advisory id, class, model, prompt version,
  and span offsets. No advisory text is stored or published, since it can name people.
- **Backtest v2:** every repo-level incident with a cut on or after the data's start, using the
  same point-in-time and leakage checks. The report gives the hit rate against chance with an
  interval, per class. It is versioned beside v1, never replacing it silently.

### F3. Ask the radar: text-to-SQL with Keystone-specific guards
- Follows the Roshni pattern: planner (one SELECT or a refusal with a reason), then the sqlglot
  guard (allowlist, no `SELECT *`, no table functions, row cap), one corrected retry,
  blank-filling narration, and the prose check from `llm/prose.py`. Code picks the chart. The
  router answers common questions with no model.
- **New guards, deterministic and each backed by golden items:**
  - *Era guard:* refuses a query that compares `metric_maint_v1` and `v2` as one series, or a
    versioned metric across the 2025-10-07 break. It explains why and offers per-era answers.
  - *As-of guard:* every answer states the data's as-of date, read from the pack's manifest.
    "Now" means that date.
  - *Absent value:* filtering on a value the column doesn't contain gives "None", plus what
    does exist.
  - *Privacy:* the pack has no actor-level tables. Questions about people are refused by the
    router before any model call.
- **Golden set first** (about 30 items, written before any prompt):
  - answers that walk the package-to-repo bridge;
  - refusals: predictions ("will X be abandoned"), people ("who maintains X"), and data the
    pack doesn't hold;
  - typed injection attempts;
  - data-borne injection: a fixture repo named like an instruction.
- CLI first, then the page on `keystone-site` (DuckDB-WASM on the query pack) and the Worker.

### F4. Signal explainer: why a repo is flagged, and what would change it
- Code computes each component's exact share of fragility (the score is a weighted mean of
  available components, so shares are exact, not SHAP estimates). It also computes the
  movement since the previous cut and a **counterfactual**: how far one component would have
  to move for the repo to leave the top decile, solved from the weights. If no single
  component can do it, code says so.
- The model only orders the drivers and writes sentences with blanks. The text is checked by
  `llm/prose.py`, and a template is the fallback.
- Framed as helpful for maintainers: "what would change this signal" (for example, more
  people reviewing releases), never "this project is failing".
- Point-in-time: it explains the score as of its cut, using only data before the cut. The
  backtest pages reuse it ("what the radar showed at the cut before the incident").

### F5. Pipeline on-call copilot (AI SRE for this pipeline)
- When `ingest`, `publish`, `backfill` or `audit` fails, code collects the failing stage from
  the run log, the last lines of the masked Actions log and the stage's metrics.
- The model classifies the failure against a cause catalog, `config/oncall_causes.yml`, built
  from the incidents already written up in ADR-074 to ADR-090: robots redirect, dropped body,
  fetch budget, empty quarantine, drift failure, contract break, cache key, quota guard, late
  hour, and so on. Each cause has a runbook line.
- **Code decides:** the quoted evidence line must occur verbatim in the log; otherwise the cause
  is "unknown". The result is added as a comment to the failure issue that
  `.github/scripts/failure-issue.sh` already opens ("[keystone] <workflow> workflow failing").
  Secrets are already masked, and the comment holds no repository data beyond names already
  public.
- Eval: the incidents behind ADR-074 to ADR-090, with logs that still exist, plus synthetic
  failures injected into fixture runs. Accuracy per cause, and the rate of "unknown".

### F6. Drift triage (self-healing, adapted to how drift works here)
- Drift detection fails a file on an unknown field or type (`parsers/drift.py`). On a failure,
  the model sees paths and types only, never values, and classifies each finding:
  - an additive field the parser doesn't read: code may auto-learn it, as `learn-drift` does;
  - a rename of a field the parser reads: the model proposes an alias;
  - a removal of a read field: a likely era break, so it drafts the `era-map.md` entry and a
    metric version bump.
- **Code decides:**
  - it knows which fields the parser reads from a list built from the parser code and tested
    against it (new in F6; no such list exists yet);
  - it checks that a suspected era break starts at one hour across event types;
  - an alias is accepted only when re-parsing every stored fixture and kept hour changes
    nothing else (no-regression gate).

  Everything except additive fields arrives as a PR with an ADR draft, never straight to main.
- Chaos eval: synthetic renames, moves and removals applied to the fixture hours; the recovery
  rate is measured and published.

### F7. Evals and LLM telemetry as data products
- Golden sets, eval runs and calls land as Parquet, then become dbt models
  (`fct_llm_call`, `fct_llm_eval_item`, `fct_incident_label`) with tests, docs and ODCS
  contracts, like every other mart. Lineage shows golden set, then eval run, then health export.
- Scoring compares result rows, not SQL text.
- **Schedule:**
  - daily: one seventh of the set, so a week covers it all;
  - weekly: three items through every chain model on its own, so a silently broken fallback
    shows up;
  - an item where every call got HTTP 429 counts as skipped, not failed.
- **Reporting:** pooled 7-day score with a Wilson interval and a by-question bootstrap.
  Per-item regressions and below-floor scores post to a new "[keystone] AI eval notices" issue,
  opened and closed the way `failure-issue.sh` handles failures. The
  `/health` page comes with the site.

## Ideas considered and left out
- **Model-written risk scores or "likely to be abandoned" labels:** no predictions.
- **Profiling maintainers:** a privacy rule.
- **A vector database / RAG over READMEs and issues:** it would do no real work over the marts,
  and it pulls in people's text. That fails the tool credibility rule.
- **Model-suggested alternative packages:** an unreviewed recommendation; F1 compares only what
  the caller names.
- **A dbt docs copilot:** the docs gate already passes, so it adds little. Revisit if coverage
  falls.

## Order, gates and owner inputs
| Rung | Content | Gate evidence |
| --- | --- | --- |
| 1 | A1 base, brief and chooser moved onto it; A2 query pack | Brief unchanged on fixtures; pack size measured |
| 2 | F1 MCP server + Action | Conformance test, recorded session, Action on `uv.lock` in CI |
| 3 | F3 golden set, then F3 on the CLI; F7 tables alongside | Golden set passing on the CLI with intervals |
| 4 | F2 Incident Atlas + backtest v2 | Gold-set precision/recall and kappa; v2 report |
| 5 | F4 explainer, F5 on-call copilot | Template parity; cause accuracy on replayed incidents |
| 6 | F6 drift triage + chaos eval | Recovery rate; no-regression gate |
| 7 | Worker, site page, prepared answers, `/health` | Static parts first; Worker needs a Cloudflare account |

Each rung: ADR(s), an independent review in `docs/reviews/`, `PROGRESS.md` updated, and
`ai[]` evidence present before anything is named in the README.

Token use is not estimated here; it is measured per feature in rung 1, and budgets are set
from those measurements against Groq's published free limits.

**Owner inputs:**
- repo secret `GROQ_API_KEY` (rung 1);
- confirming the gold labels for F2 (rung 4): done 2026-12-17, by Claude at the owner's request;
- publishing the Action or MCP server outside this repo;
- a free Cloudflare account and Turnstile key for the Worker (rung 7, free-text ask only).
