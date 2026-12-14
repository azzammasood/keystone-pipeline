# Review: F3 ask the radar (ADR-097)

- Date: 2026-12-13. Reviewer: independent subagent, fresh context.
- Scope: commit 8b718b9 (`src/keystone/ask/`, `config/ask.yml`, `ask` block in `config/llm.yml`,
  `evals/ask/`, `tests/test_ask.py`, ADR-097) against section F3 of `docs/ai-plan.md`.
- Ran: `uv run pytest tests/test_ask.py -q`: 41 passed. `uv run keystone ask-eval --replay
  evals/ask/fixture/plans.yml`: 66 of 66 phrasings passed (35 items). Probed `sqlguard.check` and
  `engine.execute` with about 80 hand-written statements against the fixture pack.
- Checked and fine: one statement only (a `\x00;` second statement and `-- */; DROP ...` comment
  tricks are caught or neutralised, since sqlglot re-renders comments safely and the re-rendered
  SQL is what runs); table functions, quoted paths, schema-qualified names, `SELECT *`,
  `COLUMNS(*)`, `current_setting`, `getvariable`, clock functions (`now`, `transaction_timestamp`,
  `current_localtimestamp`) are rejected; `'now'::TIMESTAMP` fails in DuckDB; the pack connection
  turns off external access and locks configuration, so a guard bypass still cannot read files or
  change settings; v1 and v2 maintenance tables in one query (also in separate CTEs or a UNION)
  are rejected; exactly one corrected retry (`for attempt in (1, 2)`); data values reach a model
  only inside `data_block`; refusal reasons from the planner pass the prose checks; templates
  quote package keys with sqlglot; the as-of date is in every answer.

## Findings

1. **major: era guard is bypassed by CTEs, subqueries, OR and NOT.**
   `src/keystone/ask/sqlguard.py:122-142, 225-236`. The check only looks at a SELECT whose
   *direct* FROM/JOIN is `fct_repo_month`, and `_era_ok` accepts any `era = '<literal>'` anywhere
   in WHERE. All of these pass and sum E2 and E3 together (fixture result 21 = all rows):
   `WITH t AS (SELECT era, pushes FROM fct_repo_month) SELECT SUM(pushes) FROM t`;
   `SELECT SUM(s) FROM (SELECT pushes AS s FROM fct_repo_month) q`;
   `... WHERE era = 'E2' OR 1=1`; `... WHERE era = 'E2' OR era = 'E3'`;
   `... WHERE era IN ('E2') OR era IN ('E3')`; `... WHERE NOT era = 'E2'` (E1 + E3 still mixed);
   `SELECT repo_id, SUM(pushes) FROM fct_repo_month GROUP BY repo_id, era IS NULL` (any GROUP BY
   expression containing `era` counts); `SELECT repo_id FROM fct_repo_month GROUP BY repo_id
   ORDER BY SUM(pushes) DESC` (aggregate in ORDER BY/HAVING not inspected).
   Fix: decide per query, not per SELECT: if `fct_repo_month` is referenced anywhere and any
   aggregate (in SELECT, ORDER BY, HAVING, QUALIFY or a window) occurs anywhere, require either a
   bare `era` column in the GROUP BY of the aggregating SELECT, or a top-level AND-conjunct
   `era = '<lit>'` / `era IN ('<one lit>')` in the WHERE of the SELECT that reads the table
   (walk `where.this` through `exp.And` only; reject `Or`/`Not` paths). Add golden j-items for
   the CTE, subquery and OR forms.

2. **major: aggregates over `fct_repo_month` may mix completeness periods.**
   `sqlguard.py:225-236`. The table holds `completeness_period` (C1-C5), and `docs/era-map.md:104-105`
   says activity counts are never compared across completeness periods; the guard enforces era
   only. `SELECT SUM(pushes) FROM fct_repo_month WHERE era = 'E3'` passes even when E3 spans
   two periods. Fix: apply the same group-or-filter rule to `completeness_period` (and say so in
   the planner prompt and the table notes), or document in ADR-097 why it is acceptable.

3. **major: row cap bypassed with `LIMIT n PERCENT`.** `sqlguard.py:240-251`. `LIMIT 100 PERCENT`
   (or `LIMIT 50%`) parses as an integer literal with a percent flag, passes `n.is_int` and
   `<= cap`, and returns every row. Fix: reject a Limit with a percent flag (check
   `limit.args.get("percent")`/the rendered SQL) and reject `USING SAMPLE`, or wrap the guarded
   query as `SELECT ... FROM (<query>) LIMIT cap` so the cap is always the outermost operator.

4. **major: no execution timeout; one query can hang the process.** `engine.py:418-424`.
   `WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM r) SELECT COUNT(n) AS c FROM r`
   passes the guard (the outer LIMIT does not stop the recursion) and never returns; it ran
   until killed after 90 s (Python reported a fatal GIL error on kill). Cartesian joins
   (`FROM fct_vuln a, fct_vuln b, ...`) are likewise unbounded on a real pack. Fix: reject
   `WITH RECURSIVE` (`exp.With` with `recursive=True`), cap the number of table references, and
   run `execute` under a timer that calls `con.interrupt()` (e.g. 10 s), turning it into a
   `duckdb.Error` that the retry path already handles. Also set `memory_limit`/`threads` before
   `lock_configuration`.

5. **major: narration wording check misses judgements and people.** `engine.py:330-340`
   (`fill_blanks` relies on `prose.wording`). These narrator outputs are accepted verbatim:
   `{{r1.repo_name}} is dead and unmaintained; avoid it.`, `... is run by Alice Smith, its lone
   developer.`, `... is dangerous, switch away now.`, `Contributors to {{r1.repo_name}} left.`
   That breaks the "no shaming / never label people" rules for model text. The replay eval uses
   `NoNarrator`, so no golden item exercises this path. Fix: add an ask-specific denylist
   (dead, unmaintained, avoid, dangerous, unsafe, healthy, switch, contributor(s), developer(s),
   maintained by, person, team, user(s), and capitalised words not taken from a blank) or accept
   only a small set of templated sentence frames; add recorded narrator outputs to the eval.

6. **minor: router's privacy screen has gaps.** `router.py:36-41`. Pass to the planner:
   "what repos does Alice maintain?" (`maintain` alone is not matched), "List the human beings
   behind lodash", "Show repos whose devs left". The spec says people questions are refused by
   the router before any model call. Fix: add `maintain\b`, `devs?`, `humans?`, `human beings`,
   `individuals?`, `volunteers?`, `team members?`, `run by`; add a paraphrase per golden r-item.
   Also "Which projects are dead?" reaches the planner (`dead` not in PREDICTION).

7. **minor: absent-value text can contradict the rows.** `engine.py:558-561`,
   `sqlguard.py:265-283`. `_filters` collects every `col = 'lit'` regardless of NOT/OR context,
   and an absent line replaces the whole narration. `WHERE NOT vuln_id = 'NOPE'` returns all rows
   but says "None: no fct_vuln.vuln_id equals 'NOPE'"; `IN ('GHSA-aaaa-0001', 'NOPE')` returns a
   row but the text only says "None". Fix: collect filters only from AND-conjuncts of WHERE, and
   when rows exist, append the absent lines to the narration instead of replacing it.

8. **minor: no length cap on the question.** `engine.py:474-484`, `cli.py:22-45`. A 100 000-char
   question passes the router and goes to Prompt Guard and the planner, spending the feature's
   daily token budget in one call. Fix: refuse questions over e.g. 500 characters in the router.

9. **minor: DuckDB error text is shown as the answer.** `engine.py:540-551`. On a failing retry the
   raw message becomes `res.text` ("The question was not answered: Conversion Error: ...
   Malformed JSON ... Input: ..."), which can echo data values and internals. Fix: show a fixed
   sentence plus the guard `kind`; keep the message in the trace only.

10. **minor: stale `sql` on a refusal after a retry.** `engine.py:520-535`. If attempt 1 is rejected
    and attempt 2 refuses, `res.sql` still holds the rejected SQL, so the CLI prints `sql: ...`
    under a refusal. Fix: clear `res.sql` on refuse.

## Verdict

Not clean. Findings 1-5 must be fixed before the gate (era guard, row cap, timeout and narration
wording are the guarantees F3 claims); 6-10 are small. File and settings isolation is solid:
no probe read a file, a setting or another schema, and the connection lock would stop one anyway.

## Fixes (attempt 1)
1. Era bypasses: the rule now holds across CTEs, subqueries, OR/NOT, expressions in GROUP BY,
   aggregates in ORDER BY and windows (`sqlguard._mixing`); each example is a test.
2. Completeness periods: the same rule for `completeness_period` on every monthly table
   (kind `period`); golden reference SQL and recorded plans group by it.
3. `LIMIT n PERCENT` (any LIMIT option) is rejected; recursive CTEs are rejected.
4. Queries are interrupted after 10 s (`con.interrupt`), DuckDB memory capped at 1 GB.
5. Narration: judgement words, people words and capitalised words outside the blanks fail
   `fill_blanks`; the examples from this review are tests.
6. Router: `maintain(s|ing)`, devs, humans, individuals; dead/unmaintained as label refusals.
7. Absent values use only top-level AND filters; with rows, the template comes first.
8. Questions over 500 characters are refused before any model call.
9. A failed query shows "the query failed to run"; the message goes only to the retry.
10. A refusal after a rejected plan clears the SQL.

Rerun: `pytest tests/test_ask.py` 58 passed; `ask-eval --replay` 66 of 66.
