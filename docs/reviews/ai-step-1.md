# Review: AI step 1 (shared LLM chain + query pack, ADR-094)

- Date: 2026-12-13. Reviewer: independent subagent, fresh context.
- Scope: staged diff on `claude/ai-step1-llm-base` against `main` (`src/keystone/llm/`,
  `config/llm.yml`, brief and chooser on the chain, `ai[]` in metrics and its schema,
  `export/querypack.py` + contract, `publish.yml` upload, new tests).
- Ran: `uv run pytest tests/test_llm.py tests/test_querypack.py tests/test_export_site.py
  tests/test_resolve.py -q`: 94 passed. Read every changed file, the dbt models the pack reads,
  `site.write_index`, `export/schemas.py`, `.github/scripts/data-cache.sh`.
- Checked and fine: no prompt or answer text in the ledger (sha only); ledger and output cache
  sit in `data/llm/`, inside the encrypted data cache; `ai[]` is placed at the top level of the
  metrics schema and `last_answer` is a valid date-time; `data_block` escapes `<`/`>` with
  `ensure_ascii`; `WouldCost` is re-raised by `write_brief` and not caught by `decide()`;
  `querypack/querypack.json` is indexed by `write_index` (rglob) so its asset is in `keep`, and
  Parquet assets are kept via the manifest; budgets sum to 140K/day, below the 200K figure;
  no actor columns in any pack table.

## Findings

1. **major: query pack sums across completeness periods.**
   `src/keystone/export/querypack.py:46-54` (`_monthly`). `fct_repo_day` and both
   `metric_maint_*_repo_day` models are keyed by `(activity_date, repo_id, era,
   completeness_period)`; the pack groups by `(month, repo_id, era)` and drops
   `completeness_period`. era-map.md (lines 21-22, 104-105): activity counts are never compared
   across completeness periods (C1 to C5). A month that straddles a period boundary gets one
   summed row, and across months a reader cannot tell periods apart. Also `active_days =
   COUNT(*)` counts day rows, so a day with two periods in one era is counted twice (an
   inflated number). Fix: add `completeness_period` to the month keys (rows per month, repo,
   era, period), compute `active_days` as `COUNT(DISTINCT activity_date)`, and add a test
   with a period boundary inside one month. Update the module docstring, LIMITATIONS and ADR.

2. **major: Groq reasoning output is not handled, so the brief can be rejected every run.**
   `src/keystone/llm/chain.py:206-220`. The old brief sent `reasoning: {effort: low}` to
   OpenRouter; the chain sends no reasoning control. The first link is a Qwen3 model on Groq;
   Groq's documented default for Qwen3 reasoning models is `reasoning_format: raw` (a
   `<think>...</think>` block inside `content`). Such text fails `check()` (length, numbers not
   in the facts), the brief ends `rejected`, and the retry asks the same first model again;
   a rejected text never falls through to `gpt-oss`. For the chooser, Groq refuses raw format
   with JSON mode (400), so every question spends a wasted request on link 1. Not verifiable
   offline (no key), but nothing in the code guards it. Fix: send `reasoning_format: "hidden"`
   (or `include_reasoning: false`) for the groq provider, strip any `<think>` block before
   returning `Completion.text`, and add a test with a `<think>` answer.

3. **major: a delisted OpenRouter model is now a hard stop that blocks the daily publish.**
   `src/keystone/llm/chain.py:137-138` raises `WouldCost` when a `:free` id is not in
   `/models`. Before, `narrate/cli.py` caught this and wrote a `skipped` brief; now
   `narrate brief` exits 1 (`publish.yml:168`), so the upload step (`publish.yml:180`) never runs
   and the site is not updated that day. OpenRouter routinely withdraws `:free` variants;
   absence from the list is unavailability, not a price. Fix: treat "not listed" as a skip
   to the next link (record an `unavailable` outcome) and keep `WouldCost` for a non-zero
   price, 402 or reported cost. Consider whether a genuine `WouldCost` should fail after the
   upload step (e.g. write the brief as `error`, upload, then fail the job) so $0 stays a hard
   stop without freezing the site.

4. **major: non-HTTP-status errors escape the chain uncaught.**
   `src/keystone/llm/chain.py:134-135` (`_check_free`: `raise_for_status` and transport
   errors on GET /models), `:268` (`resp.json()` on a non-JSON 200), `:247-251` (a negative
   `Retry-After` reaches `time.sleep` and raises `ValueError`). These are not `Exhausted`, so
   `ChainChooser.ask` (`resolve/chooser.py:261`) does not turn them into `DailyQuota` and
   `resolve choose` crashes mid-run (the brief survives only through its broad `except`), and
   `guard.screen` raises instead of failing closed with a reason. Fix: catch
   `httpx.HTTPError` and `ValueError` around the price check and the JSON decode, record them
   as `transport`/`http_error`, and move to the next link; clamp `Retry-After` at 0.

5. **minor: ADR claim on strict JSON schema is not backed.** `docs/DECISIONS.md` ADR-094
   ("Groq supports it on all three ids") versus `chain.py:216-220`, which always sends
   `strict: true`. Groq's structured-output docs list strict mode for the gpt-oss models;
   the Qwen preview is not shown to support it. No test or live check backs the claim. Fix:
   drop the claim or verify it with the first live key and record the evidence; if
   unsupported, send `json_schema` without `strict` (or `json_object`) for that link.

6. **minor: an oversize or failed pack leaves a mixed directory.**
   `src/keystone/export/querypack.py:188-230`. Old Parquet files are deleted and new ones
   written before the size check; on `PackTooLarge` (or a COPY error) the directory holds new
   Parquet files beside the previous run's `querypack.json` (restored from the data cache),
   whose sha256 values no longer match. Today the step failure stops the job (and with it the
   whole site upload, `publish.yml:166`, for a size ADR-094 says is unmeasured). Fix: build
   into a temp dir and swap in only on success; consider letting a pack failure skip the pack
   (remove `querypack/`) instead of failing the site publish.

7. **minor: brief `error`/`rejected` rows name the chain fingerprint as `model`.**
   `src/keystone/narrate/brief.py:200,207` with `model=chain.fingerprint`
   (`narrate/cli.py`). The published `model` becomes `qwen/...>openai/...>...:free`, a string
   that is not a model id; the schema allows it, but readers of `brief.json` lose the old
   meaning. The input hash using the fingerprint is fine. Fix: use `answered_by()` or `null`
   for these rows, or document the field as "model or chain".

## Verdict

Not clean for the gate. Findings 1 to 4 are major (an era/period mixing rule broken in a
published table, a likely-dead brief on the first link, and two paths that turn
unavailability into a failed publish or a crash). No path spends money and no `WouldCost` is
swallowed; no privacy leak found. Fix 1 to 4, address or document 5 to 7, then rerun.


## Fixes (2026-12-13, first attempt)
1. Query pack groups by completeness period too; `active_days` counts distinct days. Test
   with a period boundary inside one month.
2. Per-model `extra` options in `config/llm.yml` (`reasoning_format: hidden` for Qwen on Groq,
   low reasoning effort on OpenRouter) and `strip_reasoning()` on every answer. Tested.
3. An unlisted `:free` model or a failed listing is skipped (`unlisted` / `transport`); only a
   listed non-zero price raises `WouldCost`. Tested.
4. A non-JSON 200 is `empty` and moves on; a negative Retry-After waits 0 s; the guard fails
   closed on every chain error except `WouldCost`. Tested.
5. ADR-094 no longer claims strict mode on all three Groq ids.
6. The pack is built in a staging directory and swapped in only when complete (a failed build
   leaves the last good pack untouched, tested); the publish step is `continue-on-error`.
7. Brief `error`/`rejected` rows name the model that answered last, or none.

## Re-review (2026-12-13, after the first fix attempt)

- Ran: the same four test files: 100 passed. Read the staged diff of `llm/chain.py`,
  `llm/config.py`, `llm/ledger.py`, `llm/guard.py`, `config/llm.yml`, `narrate/brief.py`,
  `export/querypack.py`, `publish.yml` and ADR-094.
- Findings 1 to 7 are fixed as described. Checked: months are keyed by era and
  `completeness_period`, `active_days` counts distinct days; `strip_reasoning` also handles an
  unclosed `<think>`; `unlisted`/failed listing skip to the next link while a listed price still
  raises `WouldCost`; the non-JSON 200, a negative Retry-After and guard errors are handled
  (guard re-raises only `WouldCost`); the pack swaps in from a staging dir; rejected/error brief
  rows no longer carry the fingerprint; ADR-094 now marks strict mode on the Qwen id as
  unverified.

R1. **major: `extra` can override the $0 guards.** `src/keystone/llm/chain.py:238`
   (`body.update(link.extra)`), `src/keystone/llm/config.py:29` (`extra: dict[str, Any]`,
   unchecked). `extra` is applied after `model` and `usage` are set, so an entry such as
   `extra: {model: some/paid-model}` on an OpenRouter link sends a non-`:free` id while the
   `:free` validator and `_check_free` only check `link.model`; `extra: {usage: {include:
   false}}` turns off the cost report that the zero-cost check reads. It needs a config edit,
   but the validator exists to catch exactly such edits. Fix: in `LlmConfig` reject `extra`
   keys `model`, `messages`, `usage`, `max_tokens`, `response_format`, `stream` (or allow only
   `reasoning`, `reasoning_format`, `include_reasoning`), and apply `extra` before the fixed
   keys; add a config test.

R2. **minor: a failed listing is re-fetched, unpaced, on every call.**
   `src/keystone/llm/chain.py:147-152`. When GET `/models` fails, nothing is cached, so each
   `complete()` (each chooser question, up to 200 per run) sends another listing request that
   bypasses `_pace` and the policy's 0.25 req/s for openrouter.ai (CLAUDE.md polite client).
   Fix: pace the GET through `_pace(p.host)` and remember a failed listing for the rest of the
   run (skip that provider's links without a new request).

R3. **minor: a failed pack leaves its staging dir inside the published site dir.**
   `src/keystone/export/querypack.py:194-210`. The staging dir is
   `data/publish/site/querypack.staging`; only `PackTooLarge` removes it. A COPY or warehouse
   error (now `continue-on-error`) leaves partial Parquet files there, which the upload step's
   `find ... -name '*.parquet'` uploads as `querypack.staging__*.parquet` and the keep loop
   then deletes again; the dir also lands in the data cache. Fix: wrap the build in
   `try/except: shutil.rmtree(out); raise`, or stage outside the site dir (e.g. a temp dir
   on the same filesystem).

### Final verdict

Not clean for the gate: R1 is a $0 guard bypass through config (small fix). R2 and R3 are
minor. Nothing spends money today with the committed `config/llm.yml`, no `WouldCost` is
swallowed, and no privacy or era/period mixing remains.


## Fixes (2026-12-13, second attempt)
- R1: `extra` may set only reasoning options (`EXTRA_KEYS` in `llm/config.py`, checked when the
  config loads) and is applied before the fixed keys, so it can never change the model, the
  cost report or the limits. Tested with `model`, `usage`, `max_tokens` and `messages`.
- R2: the OpenRouter listing is paced like any request to that host, and a failed listing is
  not asked again in the same run. Tested.
- R3: any exception during the pack build removes the staging directory. Tested with a
  warehouse that has no marts.

Second attempt complete (CLAUDE.md allows two). These fixes were checked by tests, not by a
third review.
