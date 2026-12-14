# Review: AI feature F5, pipeline on-call copilot (ADR-099)

Independent review of the staged change (catalog, `src/keystone/oncall/`, `oncall-triage.sh`,
the four workflows' `oncall` jobs and failure steps, `config/llm.yml`, `evals/oncall/`,
`tests/test_oncall.py`, ADR-099). Checked against `docs/ai-plan.md` F5 and CLAUDE.md.
Run here: `pytest tests/test_oncall.py` 19 passed; `mypy src/keystone/oncall` and `ruff check` /
`ruff format --check` clean. Edge cases below were reproduced with a scratch script against the
real code path (`evaluate.synth_log` + `MockModel`).

What holds: triage cannot mask or change the original failure (job-level `continue-on-error`,
runs only after `failure()`, the failure step's addition ends `|| true`, the script exits 0 on
every path). Model keys reach only the triage step; no `${{ }}` expression is expanded into a
script (template injection: none). Permissions are minimal for the job. Fixtures hold no
emails or logins; the only account in URLs is the repo owner (`parity-47045986062.log`); the
rest is package/repository names. Every catalog ADR citation exists and matches its subject
(quota floor ADR-038, MD5 ADR-018, Maven 429 ADR-092, lineage cap ADR-085, ...). The eval
report's numbers equal what `keystone oncall eval` produces (the test pins it) and the ADR
states honestly that the real set is in-sample and no live model was measured.

## Findings

1. **major**: `src/keystone/oncall/logs.py:60-65` (failing step = first `##[error]`) vs
   `.github/workflows/publish.yml:165-169`. The publish job has a `continue-on-error: true`
   step (Query pack). When it fails, Actions still writes `##[error]Process completed with
   exit code 1.` and the job goes on; if a later step then fails, triage reads the query-pack
   step as "the failing step" and misses the real cause. Reproduced: an earlier soft
   `##[error]` plus a later `httpx.ReadError` gives `unknown` with step `echo warn` instead of
   `registry_body_dropped`. Fix: take the last `##[error]` that precedes the first
   `if: failure()` step (the group whose header contains `failure-issue.sh`), or have
   `oncall-triage.sh` pass the failed step from `GET /actions/jobs/{id}` (`.steps[] |
   select(.conclusion=="failure")`, continue-on-error steps conclude `success`) and select that
   section. Add a test with a soft error before the real one.

2. **major**: `src/keystone/oncall/triage.py:227-230` (`check_answer`). "Verbatim" is a
   substring test of >= 8 characters, and the tail always contains the Actions line
   `##[error]Process completed with exit code 1.` (the section ends with it). So any catalog
   id plus evidence `Process completed with exit code 1.` passes the check (reproduced: the
   model names `duckdb_out_of_memory` for a `ConnectionResetError`, evidence accepted). A
   fragment such as `rror: [Errno 104] Conn` is also accepted and silently widened to the
   whole line. Fix: require `evidence == line.strip()` for some tail line; exclude generic
   lines from being evidence (`##[error]Process completed with exit code`, `##[error]The
   operation was canceled.`, `Traceback (most recent call last):`, lines under ~20 chars);
   add eval cases `generic-exit-line` and `fragment-evidence` expecting `unknown`.

3. **minor**: `src/keystone/oncall/triage.py:224` + `render` line 308. The model's raw
   `cause` (40 chars) is written unfenced into the public issue comment, and `t.model` /
   `LlmError` text likewise (line 282). Reproduced: `"@azzamverse ping"` renders as
   `model named '@azzamverse ping'`, which would notify that account (CLAUDE.md: anything under
   azzamverse is a hard stop) and lets a model put arbitrary markdown in a public comment.
   Fix: do not echo model output: "model named an id outside the catalog"; put model name and
   error text in backticks (strip backticks) or drop them.

4. **minor**: `src/keystone/oncall/triage.py:157-165` (`stage_from_log`). The `oncall-stage:`
   payload is not validated: `{"stage":"x"}` builds `StageFacts(seconds=None, detail=None)`
   and `StageFacts.line()` then raises `TypeError` (`{None:.1f}`) / `AttributeError`, so the
   whole note is lost ("Triage failed to run"). Fix: validate with a pydantic model (or
   `runlog.StageRecord`) and `continue` on `ValidationError`; test a malformed line.

5. **minor**: `.github/scripts/oncall-triage.sh:17-18`. Under `set -o pipefail`,
   `gh api --paginate ... | head -n 3`: with more than one page of jobs (a large backfill
   matrix) `head` exits early, `gh` gets SIGPIPE, the pipeline fails and `|| jobs=""` reports
   "no failed job found". Fix: limit inside jq (`[.jobs[] | select(...)] | .[:3][]`, or
   `--jq` without `head`) and drop `head`.

6. **minor**: `.github/scripts/oncall-triage.sh:27`. The job-log endpoint serves a job once it
   has completed, also while the run is still in progress (the script correctly uses the REST
   endpoint, not `gh run view --log`, which refuses in-progress runs), but the blob can lag the
   job's completion by seconds and then 404s. No retry. Fix: retry 3 times with
   `sleep 10`; also check the file is non-empty before triaging.

7. **minor**: `config/oncall_causes.yml:20`. `secret_missing` matches only the workflows'
   `::error::secret X is not set` echo. `data-cache.sh:17` and `actor-data.sh:12` stop with
   bash `${VAR:?secret X is not set}`, which prints `...sh: line 17: VAR: secret VAR is not
   set` (no `##[error]` prefix); reproduced as `unknown`. Fix: add
   `': secret \S+ is not set$'` and a synthetic case with that exact bash format.

8. **minor**: failure steps in `ingest.yml`, `publish.yml`, `backfill.yml` (`if: failure()`).
   The stage line runs after `failure-issue.sh` in a `bash -e` step, so a failing issue script
   (gh outage) also drops the stage line. Fix: print `keystone oncall stage || true` first,
   then `bash .github/scripts/failure-issue.sh` (the step's result is unchanged).

9. **minor** (test gap): `evals/oncall/cases.yml`, `tests/test_oncall.py`. Production reads the
   full REST job log (`Set up job`, setup actions' own `##[group]`s, the `if: failure()` step,
   `Post` steps, `Complete job`), but every real fixture is `gh run view --log-failed` trimmed
   to the failing step and the synthetic base is a 120-line trimmed excerpt. Findings 1 and 2
   went unseen for this reason. Fix: add at least one untrimmed REST log of a failed job (the
   public repo's own; check it for people data as above) as a real case, plus unit tests for
   findings 1-5. `oncall-triage.sh` has no test or shellcheck run; add it to pre-commit if
   shellcheck is already used for `.github/scripts`.

10. **nit**: `config/oncall_causes.yml:103` `^error=[1-9]\d* ` relies on `error` sorting first
    in `sources/gharchive.py:80` (`sorted(self.counts)`); a new count key such as `cached`
    would silently break it. Use `(?:^| )error=[1-9]\d*\b`.

11. **nit**: `docs/DECISIONS.md:5`. ADR-099 is inserted above ADR-102 in a "newest first" file
    (ADR-102 is already on main). If 095-101 are reserved for F1-F4/F6, say so once in
    `docs/ai-plan.md`; otherwise number it ADR-103.

12. **nit**: `src/keystone/oncall/cli.py:59-68` rebuilds `Triage` positionally to change the
    reason; `dataclasses.replace(result, note_reason=...)` is shorter and safe against field
    reordering.

Verdict: changes requested. No blocker; fix majors 1-2 (with tests and a regenerated eval
report) and minors 3-5 before merging; the rest can follow.

## Resolution (author, 2026-12-13)
- 1 fixed: the failing step is the last `##[error]` before the failure step (`logs.py`); test
  `test_failing_step_is_last_error_before_failure_step`.
- 2 fixed: evidence must equal a whole tail line and not the generic exit-code line; tests and
  eval cases `generic-evidence`, `fragment-evidence`.
- 3 fixed: reasons never quote model text; test `test_model_text_is_not_echoed_in_reasons`.
- 4 fixed: stage lines validated, bad ones skipped; test `test_malformed_stage_line_is_skipped`.
- 5 fixed: `awk 'NR <= 3'` reads the whole pipe (no SIGPIPE).
- 6 fixed: three tries, 15 s apart, non-empty file required.
- 7 fixed: signature `: secret \S+ is not set$`; test and eval case `salt-not-set-bash`.
- 8 fixed: the stage line runs first in each failure step (and the failing-step cutoff knows it).
- 9 partly: the continue-on-error case is a unit test over a multi-step log; no untrimmed failed
  REST log is committed (none of this repo's failed runs is recent enough to hold one
  unprinted secret-free full job log worth the size). shellcheck not added.
- 10 fixed: the pattern no longer depends on key order.
- 11 kept: ADR-099 is the number assigned to F5; 095-101 are the sibling features' (ADR notes it).
- 12 fixed: `dataclasses.replace`.
Second run: tests, ruff, mypy, zizmor, pre-commit pass; eval regenerated.
