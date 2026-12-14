# AI F2 review: Incident Atlas and backtest v2

Independent review by a fresh Claude Code subagent (read-only, no network, no live model), dated
2026-12-13. Scope: the diff against `origin/main` on `claude/ai-f2-atlas-883941`:
`src/keystone/atlas/` (label, run, evals, cli), `score/backtest_v2.py`, the `score/cli.py` and
`score/signals.py` changes, `stg_atlas__incident_labels`, `fct_incident_label` and their yml and
tests, `config/llm.yml` (`incident_label`), `config/metadata.yml`, `export/contracts.py`,
`lineage/naming.py`, `backtest.yml`, `evals/incident_label/gold.yml`, `tests/test_atlas.py` and
the new tests in `tests/test_score.py`, against `docs/ai-plan.md` F2 and ADR-096. Checked with
`pytest tests/test_atlas.py tests/test_score.py` (34 passed, 2 skipped: no openssl),
`ruff check`, `ruff format --check` and `mypy` (all clean). Result: 1 blocker, 9 should-fix,
6 nit.

Privacy checks that passed: the advisory text and the model's quoted evidence are never written
(rows keep offsets and the text's SHA-256; the ledger keeps the input hash only). OSV `credits`
never reach the model, which a test checks. CLI output has counts only. Two answers are needed
for a label, and the second chain shares the run's request count, pacing dict and free-price
checks with the first.

| # | Severity | Location | Finding | Fix |
| --- | --- | --- | --- | --- |
| 1 | blocker | `score/backtest_v2.py:46-47`, `:61` | The cut is the month the **advisory was published**. Many OSV records are published long after the incident: the ossf malicious-packages import added `MAL-*` records for old incidents in bulk, and the gold set has "flatmap-stream: later MAL record". For those records the features at the cut include the incident and its aftermath (for example activity falling off after a takeover). That breaks the point-in-time rule ("only data available before the incident date") and would inflate the hit rate. The runtime leakage check only removes rows at or after the cut, so it cannot catch this. | Take the cut from the earliest date the incident is known. Carry OSV `aliases` and `related` into silver and `fct_vuln` (only `alias_count` is there today), then use MIN(published) over the alias group. Until then, use MIN(published) over labelled advisories that share a mapped repository within N months. Record `cut_basis` per incident. Add a test with an advisory published two years after an earlier related one. |
| 2 | should-fix | `backtest_v2.py:56-72`, `:151-178` | The same incident shows up as separate incidents when it has more than one record. The gold set has several such pairs (ctx GHSA+PyPI, debug GHSA+MAL, @solana/web3.js, node-ipc x3, colors x2). The Wilson interval and the binomial tail assume independent trials, so `n` is inflated and the p-value is too small. | Deduplicate before scoring: one incident per alias group, or per (sorted `repo_ids`, cut). Report how many records were merged. |
| 3 | should-fix | `backtest_v2.py:125-128`, `:152`, `:168` | An incident counts as flagged if **any** of its k mapped repositories is flagged. The chance of that is `1 - 0.9^k`, not 10%. Multi-repository incidents make the hit rate look better than chance when it is not. | Use a per-incident chance `1 - 0.9^k_scored` and a Poisson-binomial tail (exact DP, cheap). Or score one repository per incident. Report the mean chance rate. |
| 4 | should-fix | `backtest_v2.py:103-105` | The reference set is built once per cut with **every** target of that cut forced in (`v1._reference(sig, rules, found)`). Inactive targets from other incidents then join each incident's population. When a cut has many incidents this differs from v1's rule (active repositories plus that incident's own repositories). | Keep `sig` per cut, but build `pop` per incident with `v1._reference(sig, rules, i.repo_ids)`. |
| 5 | should-fix | `atlas/run.py:237-245`, `:291-292`, `:304` | The `modified` check comes after the two model calls, so a record without `modified` spends 2 requests and gets no row. `pending` keeps `modified_at is None` candidates, so this happens again on every run. `except ValueError` also catches pydantic `ValidationError` and any other bug, and reports it as "no modified time". | Parse `modified` before `ask`. Use a dedicated `UnusableRecord` exception and catch only that. Drop None-modified candidates in `pending`, or record them as skipped. Add a test asserting no request is sent. |
| 6 | should-fix | `atlas/run.py:83-88`, `:243`, `:299-305` | The decision is keyed on the record's `modified` from the bucket. `pending` compares it with the warehouse's `fct_vuln.modified_at`. When the bucket is newer than the last warehouse build, the two never match, so the advisory is asked again on every run until the warehouse is rebuilt. | Store the candidate's `modified_at` as well, or treat a decision as covering any candidate whose `modified_at` is at or before the decision's. Add a test with a record newer than the candidate. |
| 7 | should-fix | `atlas/run.py:205-223`; `config/llm.yml:23-27`; ADR-096 | Independence is only by model id. The chain has `openai/gpt-oss-120b` and `openai/gpt-oss-20b`, one family. When qwen fails or is rate limited, the pair is gpt-oss/gpt-oss, and their errors are correlated, which undercuts "two different models agreeing" and kappa. If the chain has a single model, `rest` is empty, `Exhausted([])` has `configured == False`, and the run reports "no key set". | Add a `family` field to chain links and exclude the first answer's family in `_second`. Store both families, or say in the ADR that the pair can share a family. Give the empty-chain case its own message. |
| 8 | should-fix | `.github/workflows/` (no `atlas` step); `run.py:64-88` | No workflow runs `keystone atlas label` or `atlas eval`. `silver/atlas/incident_labels` sits under git-ignored `data/` and is not persisted between Actions runs. So production `fct_incident_label` is always empty, backtest v2 always reports nothing scored, and the decided/pending skip has nothing to read in CI. ADR-096 says the first run "happens in Actions". | Add a scheduled or dispatch job (key from secrets, `--limit`) that restores and saves the labels (a Release asset, as other silver), then rebuilds. Otherwise log the gap in PROGRESS.md as an open step. |
| 9 | should-fix | `dbt/models/marts/fct_incident_label.sql`; `backtest_v2.py:60-68` | Neither the mart nor `load` filters `fct_vuln.withdrawn_at`. An advisory withdrawn after it was labelled stays a published incident and is scored. | Join `fct_vuln` in the mart (or in `load`) with `withdrawn_at IS NULL`. Add a `relationships` test from `fct_incident_label.vuln_id` to `fct_vuln`. |
| 10 | should-fix | `config/llm.yml:41-59`; `run.py:229,232` | The feature budgets now total 240K tokens a day. The comment still says they "stay well under one model's share" (about 200K). `max_tokens=600` with reasoning models (gpt-oss counts reasoning in completion tokens) may truncate answers into `unparseable`, which would show up as abstentions rather than as a cost. There is no $ risk (free quota, `WouldCost` guard), but the 1.5K-a-request figure is unmeasured. | Fix the comment. Check `max_tokens` and tokens per request against the ledger after the first live run and record them in the ADR, as it already says it will. |
| 11 | nit | `atlas/label.py:97-105` | The 15 to 400 length bounds are checked on the quote, not on the matched span. With whitespace-flexible matching the span in the text can fall outside them. | Check `end - start` of the match too. |
| 12 | nit | `_staging.yml` (stg_atlas), `assert_incident_label_span_is_valid.sql` | Missing tests: `not_null` on `outcome`, `reason`, `prompt_version` and `labelled_at`; a consistency test that `outcome = 'labelled'` holds exactly when `incident_class` is not null and `reason = 'agreed'`; a span-length bound. | Add them. |
| 13 | nit | `evals/incident_label/gold.yml` | There are no `unclear` items, so correct abstention is never measured. maintainer_handover has n=1 and malicious_release n=3, so their precision and recall carry no information. Gold classes come from public reporting, while the prompt says "decide only from the advisory text". | Add a few items with genuinely generic text as `unclear`, and more handover and release items if they exist. Have `report_md` print n beside each class and state the text-vs-reporting gap. |
| 14 | nit | `backtest_v2.py:75-77`, `:185`, `:231-232` | With no rollup data, every incident counts as "before the data's start (no data)". `data_start` is rounded down to the month, so a partial first month counts as in the data (it is then gated as partial). | Report "no rollup data" separately from "before data start". |
| 15 | nit | `atlas/label.py:144` | A single vote that passes its checks gets reason `agreed`. | Use `passed` for one vote and keep `agreed` for the decision. |
| 16 | nit | `label.py:52-53`; ADR-096 | `protestware` states the maintainer's intent ("deliberately shipped"). It is published per advisory, not per person, but for a single-maintainer package it points at one person. | Note in the ADR that site and README wording stays at package level ("sabotage release signalled by the advisory") and never names or characterises the maintainer. |

## Verdict

Not clean. The labeller side holds its privacy and $0 rules, its two-answer budget sharing works,
and lint, types and tests are clean. Backtest v2 is the problem: finding 1 puts post-incident
data into the features, and findings 2 and 3 overstate significance, so its figures would mislead
once labels exist. Fix 1 to 9 before the gate. Findings 8 and 9 decide whether v2 ever has real
input. The nits can follow.

## Fixes (attempt 1, 2026-12-14)

| # | Outcome | Change |
| --- | --- | --- |
| 1 | fixed (partly) | Backtest v2 groups labelled advisories of one class that share a mapped repository into one incident, cut at the earliest record (`cut_basis` per incident); a test has a 2022 record of a 2019 takeover land at the 2019 cut. An incident whose only labelled record is a late re-import still gets a late cut: carrying OSV `aliases`/`related` into silver is a follow-up, recorded in ADR-096. |
| 2 | fixed | The same grouping removes duplicate records (GHSA + MAL, node-ipc x3) from n. |
| 3 | fixed | Per-incident chance 1 - 0.9^k over its scored repositories; exact Poisson-binomial tail and expected flags by chance per class. |
| 4 | fixed | Reference set: active repositories once per cut, plus each incident's own repositories (v1's rule), never other incidents' targets. |
| 5 | fixed | `modified` and text are checked before any request (`UnusableRecord`); the exception is narrowed. Test: no request is sent. |
| 6 | fixed | `pending` counts a decision on a record at least as new as the warehouse's. Test added. |
| 7 | fixed | The second answer excludes the first model's vendor family (`openai/...`); a chain with one family stops with "no model of another family" instead of "no key set". Tests added. |
| 8 | deferred | No production job runs the labeller yet (a live run needs `GROQ_API_KEY`, owner input); ADR-096 records the gap and the follow-up (a workflow that persists `silver/atlas` like the chooser's choices). PROGRESS.md is not edited by this session (brief). |
| 9 | fixed | `fct_incident_label` drops advisories OSV withdrew; backtest v2 requires every record not withdrawn. No relationships test to `fct_vuln`: gold-set labels may cover records outside the mapped ecosystems. |
| 10 | fixed | `incident_label` budget lowered to 40K tokens/day, 60 requests/run (features total 180K before other branches' blocks); measuring tokens per request after the first live run is in ADR-096. |
| 11 | fixed | Length bounds apply to the matched span. |
| 12 | fixed | not_null on outcome, reason, prompt_version, labelled_at; singular test ties `labelled` to `agreed` and a class, and bounds the span length. |
| 13 | open | Gold set has no `unclear` items and small handover/release classes: for the owner's confirmation pass (ADR-096). |
| 14 | fixed | With no rollup rows every incident is "pending data", not "before the data". |
| 15 | fixed | A single passing vote has reason `passed`; `agreed` only for a decision. |
| 16 | fixed | ADR-096 states that site and README wording stays at package level. |
