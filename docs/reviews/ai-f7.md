# Review: AI feature F7 (evals and LLM telemetry, ADR-101)

Independent review of `git diff f5458ee..HEAD` on `claude/ai-f7-evals-c2a2bd` (2026-12-13).
Scope: `src/keystone/evals/`, `evals/_example/`, the two new JSON Schemas, `stg_llm__*`,
`fct_llm_call`, `fct_llm_eval_item`, ODCS contracts, `evals.yml`, the `publish.yml` additions,
`eval-log.sh`, `eval-notices.sh`, `tests/test_evals.py`. `uv run pytest tests/test_evals.py -q`:
19 passed. Checked: an orphan checkout in a fresh `git init` repo works (git 2.46), so the first
run without an `eval-log` branch is fine on the pull side. The push side is also fine: a
first push creates the branch, and a failed rebase is aborted.

## Findings

1. **should-fix**, `contracts/eval_golden.schema.json:22-31` and `runner.py` `judge()`:
   an `expect: answer` item with neither `reference_sql` nor `reference` is valid, and
   `judge()` then passes any answer (`expected is None` -> `True`). A missing reference makes
   the score higher than it should be, with no warning. Fix: add an `if/then` to the item schema
   (`expect == answer` requires `reference_sql` or `reference`). In `judge()`, return fail with
   detail "no reference" when `expected is None` and the scorer has no reference check of its own.

2. **should-fix**, `runner.py:158` (`expected = _expected(...)` before the `try`):
   a broken `reference_sql` (or any `expected_rows` error) raises out of `run_items` and kills
   the whole run, along with the rows of the items already scored. Fix: compute `expected`
   inside the per-variant `try` (or wrap it), so the item gets `status=error`,
   `detail=type(exc).__name__`.

3. **should-fix**, `.github/scripts/eval-log.sh:102-106`: any fetch failure (network, auth,
   rate limit) is treated as "branch does not exist" (stderr is also hidden). After that,
   history is empty, so `eval notices` sees no regressions and **closes the notices issue**
   without cause. `tokens_today` also restarts from zero, so the daily token budget is no
   longer enforced. Fix: check `git ls-remote --exit-code --heads "$url" "$branch"`
   (exit 2 = missing, so make the orphan). On any other failure, exit 1. Then fetch without
   `2>/dev/null`, redacting the token if needed.

4. **should-fix**, `health.py:167-173` (`regressions`): this reads the whole history with no
   window and no check against the current golden set. If a regressed item is later deleted,
   renamed or moved to another suite, it stays a "regression" for good, so the issue never
   closes and gets a comment every day. Fix: pass the current suites' `(suite, item_id,
   variant)` keys (from `golden.load_suite`) and drop the others. Optionally, only count
   regressions whose latest result falls in the 7-day window.

5. **should-fix**, `health.py:161` (`below_floor` when `score < floor`): on day 1 of a suite,
   or for a 5-item suite, one failed variant drops the point score under the floor. The issue
   then opens and closes over and over on noise, even though the intervals computed just above
   it already show this. Fix: flag `below_floor` only when `wilson_high < floor` (or
   `bootstrap_high < floor`), or require a minimum `scored`. Keep the point score in the row.
   Document the choice in ADR-101.

6. **should-fix**, `runner.py:72-93` with `eval-log.sh` (the cache is kept for good): accepted
   outputs never expire, and lookup takes the first chain model with a hit. After one week,
   every daily score is computed from stored answers, so model drift can only show in the
   probe. A fallback model's answer, cached on a 429 day, is also reused permanently even when
   the primary model is back. This matches the requirement, but the published score does not
   say so. Fix: add `cached` (count of scored variants served from the cache) to the health row
   and schema, plus a limitation line. Optionally, add a TTL (for example 28 days) to cache
   entries so the score is renewed.

7. **should-fix**, `dbt/models/marts/_marts.yml` (`fct_llm_eval_item`): it has no grain test.
   A duplicate Parquet file in `silver/llm/eval_items` (for example, the same run copied twice,
   or a re-landed file under a new name) would double-count. Fix: add `unique_combination` on
   `[run_id, suite, eval_slice, item_id, variant, model]`, using
   `coalesce(model, '')` if the macro does not handle NULL. Add the same test in the ODCS
   contract.

8. **should-fix**, `eval-log.sh:121-125`: there is a 50 MB tree cap but no retention. Eval
   Parquet files, ledger days and cache entries only accumulate, so one day the push fails
   (exit 1) every day after. Git history on the public branch also grows without limit. Fix:
   before the size check, prune `silver/llm/eval_items` and `llm/calls` older than a stated
   horizon (for example 60 days, which is longer than the 7-day window and the regression
   look-back), and log it. Record the horizon in ADR-101.

9. **nit**, `evals.yml:52-73`: if `eval run` or `eval probe` fails after calling models, the
   push step is skipped. That run's ledger lines are lost, so the next run's `tokens_today`
   undercounts. Fix: run the `eval-log.sh push` step with `if: success() || failure()` (the
   rows written before the failure are real data).

10. **nit**, `evals.yml:64-69`: when the run step skipped (no key, or no suite), `notices`
    still runs on the old history and can close the issue with "no regression ...", although
    nothing was evaluated. Fix: have `eval run` write a marker (or exit-status output) and skip
    the close in `eval-notices.sh` when nothing ran. Alternatively, word the close comment as
    "no current notice".

11. **nit**, `runner.py:181-184`: an exhausted chain whose attempts were only `transport` or
    5xx is `error`, and so it counts as not passed and as a regression. A provider outage
    then shows up as a quality drop. Consider `skipped` for chains that are only
    transient-failure (or count them separately), and record that in ADR-101.

12. **nit**, `golden.py:133-136`: `slice_of` is a hash mod 7, so slice sizes vary with the
    hash. Small suites get empty days and days of 2-3 times the average (which hits
    `requests_per_run: 80`). It is deterministic and covers every item once a week, as
    required. Optional: sort items by hash and use rank mod 7 for even slices, accepting that
    adding an item reshuffles them.

13. **nit**, `cli.py:219`: `--as-of` without an offset gives a naive datetime, and
    `health_rows` then raises `TypeError` when comparing it with UTC-aware `run_at`. Fix:
    `.replace(tzinfo=UTC)` when `tzinfo is None` (all timestamps UTC).

14. **nit**, `publish.yml:85-96`: `eval land` runs before the run's own LLM stages
    (`resolve`, `narrate brief`), so `fct_llm_call` shows those calls one run later. This
    relies on `data/llm/calls` surviving in the data cache. Fine, but say so in the ADR, or
    land again before `warehouse build` if possible.

15. **nit**, `cli.py:132` (`eval probe` defaults to `_example`): the weekly probe checks
    each model on the toy text-to-SQL task only. It catches dead or withdrawn models and
    format breaks, but not feature-specific failures. Switch the default to the first real
    suite once one exists (note it in PROGRESS.md).

16. **nit**, `cli.py:204-205` (`_floors()` loads every suite): one malformed golden file
    makes `eval health`, and so the publish run, fail. Catch `GoldenError` per suite, log it,
    and keep that suite's floor as `None`.

## Checked and fine
- Secrets only on the two model steps. `persist-credentials: false`. Actions are SHA-pinned.
  The job is gated on `vars.KEYSTONE_SCHEDULES`, and `PROBE` is computed without injection.
- `eval run` and `eval probe` exit 0 with a message when there is no suite, no slice item or
  no key. `WouldCost` exits 1.
- 429-only means `skipped`, and no key means `skipped`. `OverBudget` and `Disabled` stop the run
  and add no invented rows. The probe neither reads nor writes the cache.
- Wilson formula, seeded by-question bootstrap, latest-scored-per-variant pooling, window bounds.
- dbt SQL is portable (`CAST(... AS DATE)` under `TimeZone: UTC` in profiles; `status = 'pass'`).
  The ledger holds no prompt and no answer. Eval `detail` is code-written only.
- eval-notices.sh follows failure-issue.sh (title key, open/comment), plus close when clean.

## Verdict
No blocker. Fix should-fix 1-8 (1-3 and 7 are small, and 3 directly affects issue correctness
and the token budget), then rerun `pytest tests/test_evals.py` and `warehouse build`. The nits
can go in one follow-up commit or be logged in ADR-101.

## Fixes (2026-12-14, attempt 1)
- Answer items with no reference never pass; scorers of non-row suites set `Response.correct`.
- `expected_rows` runs inside the per-item try: a broken reference is that item's `error`.
- `eval-log.sh`: `git ls-remote --exit-code` tells "no branch yet" (exit 2) from a failure
  (stop); push drops ledger days and eval rows older than 120 days before the 50 MB cap check.
- Regressions only for items still in today's golden sets; below floor only when the whole
  Wilson interval is under it; the cache's effect on day-to-day scores is a stated limitation.
- `fct_llm_eval_item` has a uniqueness test; land and push run after a failed step (`!cancelled()`).
- Naive `--as-of` is refused with a message.
- Left as is: probe default `_example` (no data dependency, by design); errors from transport
  failures count as not passed (ADR-101: only all-429 is a skip); uneven daily slice sizes
  (hash-based, stateless); publish lands its own calls before the brief (they land next day).
