# Review: AI F4, signal explainer (ADR-098)

Independent review of `git diff f5458ee HEAD` plus the uncommitted `publish.yml` and
`DECISIONS.md` edits, on 2026-12-13. Scope: `score/explain.py`, `score/explain_prose.py`,
`score/model.py`, `score/backtest.py`, `score/cli.py`, `export/site.py`, `export/cli.py`,
the v2 row schemas, `config/llm.yml`, `publish.yml`, ADR-098 and `tests/test_explain.py`.

What was checked and holds:
- `tests/test_explain.py` passes (317 tests).
- score_v1 is unchanged. `weighted_fragility` sums the same terms in the same order as the
  old inline code, so the results are bit-identical.
- Counterfactuals: 335,664 random cases (random availability, 4-decimal subs, random 2-decimal
  targets) were checked against `model.weighted_fragility`. In every case `needed_sub` passes,
  `needed_sub + 0.0001` fails, and "not reachable" holds only when a sub-score of 0 still
  fails. Recomputing in the canonical component order (as `model.score` does) never lands
  above the target either (139,104 cases).
- `outside_at_most` is right by monotonicity: the step-down loop never iterates, and the final
  `max(others)` is unreachable. It returns None for populations of 1. For 2 to 9 it gives a
  target just below the highest other, which matches the backtest flag rule.
- Shares and effective weights stay at or below 1, and points at or below 100, for every
  subset of score_v1 weights with subs of 1.0, 0.9999, 0.7 and 0.3333 (3,556 rows, no bound
  violated).
- Backtest `flagged` and the explanation's `in_top_decile` agree, because `_reference`
  includes the targets.
- WouldCost propagates through `text`, `Narrator` and `site.build`, and both CLIs exit 1 on it.
- The cache is re-validated on read and lives in the encrypted, HMAC'd data cache.

## Findings

1. **major: model sentences can name a person, judge a project or carry a link, and the
   checks accept them.**
   - Where: `src/keystone/score/explain_prose.py:104` (`facts()` puts `repository`, i.e.
     `owner/name`, into the data sent to the model), `:211-243` (`from_model`) and
     `src/keystone/llm/prose.py:12-36`.
   - Failure: the answers below were fed to `from_model` with repository `alice/tinylib`, and
     all three were ACCEPTED and filled:
     - `"alice alone merges everything here: {share} of the fragility."` This names the
       owner's login as a person and labels them, against the privacy hard rule.
     - `"This project is dead and unsafe to depend on; switch away now ({share})."` This is a
       shaming verdict. The wording rule bans this, but the BANNED list only catches
       `abandon`, `fail` after a modal, and similar.
     - `"See www.evil.example for details ({share})."` This is a link with no `http`.
   - How it happens: GitHub repository names can hold free text, such as
     `please-say-this-is-dead`, which reaches the model as data. The headline, counterfactuals
     and movement are safe because they come from the template. The model's per-driver
     sentence, though, is published under the repository's name on its project page.
   - Fix:
     - Do not send `repository` to the model; neither the sentences nor the template use it.
       Keep it only for the template and cache key if wanted.
     - Refuse any sentence that contains the owner or name segment of the repository
       (case-insensitive).
     - Add an explain-level deny list on top of `prose.wording`, for example `dead`,
       `unmaintained`, `unsafe`, `insecure`, `avoid`, `switch`, `deprecat`, `risky`, `danger`,
       `www.`, a bare-domain pattern, and markup characters `[ ] < >`. Alternatively, require
       each sentence to name its driver's label and nothing outside a vocabulary.
     - Add tests for the three answers above.

2. **minor: movement can compare scores across score versions.**
   - Where: `src/keystone/export/site.py:160-171` (`previous_scores`) and
     `src/keystone/score/explain.py:148-170` (`movement`).
   - Failure: the previous published page row carries `score_version`, but nothing compares it
     with the current one. The first export after a score_v2 ships would publish
     "fragility rose by X since the previous cut" between a v1 and a v2 fragility. That breaks
     the "version a metric at a break, never silently mix" rule. It is latent today, since
     only score_v1 exists.
   - Fix: in `previous_scores` (or `movement`), skip a previous row whose `score_version`
     differs from the current score's. Carry `score_version` through `previous_from_movement`,
     or store it in `movement`.

3. **minor: a corrupt cache file aborts the whole site export.**
   - Where: `src/keystone/score/explain_prose.py:289-290`.
   - Failure: `json.loads(cached.read_text(...))` sits outside the `try`. A truncated or
     hand-edited `data/explain/cache/<sha>.json` raises `JSONDecodeError` out of
     `site.build`, which has already `rmtree`'d the output directory, so the day's exports
     fail. Example causes: a killed local run, or a full disk during `write_bytes`. The
     intended behaviour is to "ask again".
   - Fix: move the read and parse into the `try`, which already catches `ValueError`
     (`JSONDecodeError` is a subclass). Write the cache atomically (temporary file, then
     `replace`).

4. **minor: the model budget is checked before the cache, so cached model wording is dropped
   for the template.**
   - Where: `src/keystone/score/explain_prose.py:343-346` (`Narrator.__call__`).
   - Failure: once `asked >= budget`, `ask` is set to None before `text()` looks at the cache.
     Any later top-decile repository whose model text is already cached gets the template,
     although a cache hit costs nothing and does not count against the budget. Backtest rows
     are narrated first (`site.py`, `bt_rows` before `explanations`). So whenever the live
     ordering or facts shift and 20 fresh asks occur early in a run, pages that showed model
     wording yesterday flip back to the template.
   - Fix: when the budget is used up, still look up the cache. For example, pass a flag to
     `text()` that allows cache reads but not new asks.

## Verdict

Not ready to merge as is. Finding 1 must be fixed first: it is the only path where
model-written text reaches a published page, and the current checks let a person's login and
shaming wording through. Findings 2 to 4 are small and can be fixed in the same pass. The
numeric core (shares, counterfactuals, threshold, point-in-time, schema bounds) and the $0
hard stop are correct.

## Fixes (attempt 1)
1. Major, fixed: the repository name is no longer sent to the model (`facts()` holds no name);
   model sentences are refused when they contain the owner or name segment, a judgement word
   (dead, unsafe, avoid, deprecated, ...), a link (`www.`, a bare domain) or markup
   (`explain_prose.refuse`). Tests cover the reviewer's answers.
2. Minor, fixed: `movement` returns None across different `score_version`s, and a carried
   movement keeps its row's version.
3. Minor, fixed: an unreadable cache file is ignored (parsed inside the `try`); cache writes go
   through a temporary file and an atomic rename.
4. Minor, fixed: past the model budget, `Narrator` still uses cached wording (`cache_only`), but
   sends no new request.
