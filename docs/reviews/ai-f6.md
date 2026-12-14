# Review: AI F6 drift triage (ADR-100)

Independent review, 2026-12-13, of `git diff origin/main` plus the staged files on `claude/ai-f6-drift-3f120a`.
`uv run pytest -q tests/test_drift_triage.py tests/test_read_paths.py`: 15 passed (85 s).

Checked and fine:
- (1) Parser output does not change. `config/drift_aliases.yml` is empty, and `parse_file` only calls `apply_aliases` behind `if aliases:`.
- (2) The model gets only id, kind, scope, path, JSON types and the read flag; a test asserts these keys. `WouldCost` is re-raised (`triage.py:576`) and a test covers it.
- (3) Matching rows by `source_line` is sound. Every line becomes an event or a quarantine row, so `q_after <= q_before` means no row is lost. Any change to a value that was not None (including the bool `actor_is_bot`) is rejected.
- (7) README and ADR numbers match `results.json`: 9/9, 8/8, 2 wrong, 4/4, 4/4, 2/2, 0 unsafe, 0 findings in 7 clean runs. `READ_PATHS` holds 56 paths.
- (8) Wording is fine.

## Findings

1. **should-fix**, `src/keystone/parsers/triage.py:431`. A model pairing can crash the whole triage. If the model pairs a missing read path with an array path (`payload.x[]`, an `unknown_field` the observer emits), `Alias(...)` raises a pydantic `ValidationError` in `decide()`. Reproduced with `decide([missing_read payload.head, unknown_field payload.x[]], {f1: rename->payload.x[]})`.
   Fix: skip non-plain sources before building the alias (`"[]" in src.path`), or catch `ValidationError`, set `pair_notes[f.id]` and `continue`. Add a test.

2. **should-fix**, `triage.py:480-495`. An era break counts as "confirmed" with no evidence after its start. When a removal begins in the last hour of the run, `later` is empty, so "stays missing in every later hour" is trivially true. 3 of the 4 "correct" era-break verdicts in `results.json` are this case (every one-step removal case), and no case has a field that comes back.
   Fix: require at least one later hour with `>= min_events` of the scope; otherwise use `confirmed=False`, reason "no later hour". Add a chaos case where the field returns, then re-measure and update README and ADR-100.

3. **should-fix**, `read_paths.py:129-130`, `triage.py:206`. Read paths deeper than `MAX_DEPTH` are blind spots. These are `payload.issue.user.id/login` and `payload.pull_request.user.id/login`. The shape observer stops at depth 3, so neither the registry nor `missing_read` sees a rename or removal of these four paths, and the author key goes empty without a signal.
   Fix: add a full-depth presence check for `READ_PATHS` in `shape_of` (count per scope per path), or state the blind spot in ADR-100 and the README.

4. **should-fix**, `triage.py:581` and ADR-100. The gate's coverage is overstated. The spec asks for a re-parse of "every stored fixture and kept hour"; the gate re-parses only the fixtures plus the run hours. The fixtures are E0 to E3 hours and an alias is scoped to one era, so most `hours_checked` can never change.
   Fix: add the kept hours of `alias.era` (from the manifest), and report `hours_applied` (hours holding the source) next to `hours_checked`. Otherwise, log the narrower scope as a spec deviation in ADR-100.

5. **nit**, `triage.py:347-350`. The check "changes nothing in hours without the new path" can never fail, because `apply_aliases` only acts when the source is present. The real guarantee is "fills only None values, rescues quarantined lines, adds no quarantine".
   Fix: say exactly that in ADR-100 and the docstring, and drop or keep the check as defensive.

6. **should-fix**, `triage.py:719,738-743`. The cleanup in `branch()` has gaps.
   - (a) With a detached HEAD (the Actions checkout of a PR), `current == "HEAD"` and `git switch HEAD` fails inside `finally`. That masks the result and leaves the tree on the new branch.
   - (b) On failure, the empty branch `name` stays behind, so a rerun is refused with "exists".
   - (c) Files written before `git add` that did not exist before (untracked) survive `reset --hard`.
   - None of this is tested.

   Fix: record `rev-parse HEAD` and, when detached, switch back with `git switch --detach <sha>`. On failure, run `git branch -D name` after switching back and unlink new untracked outputs. Add a test with a failing commit hook that asserts the original branch, a clean tree and no branch left. Main itself is safe: `switch -c` always comes first and main and master are refused.

7. **should-fix**, `src/keystone/parsers/triage_cli.py:111-129`. Using `--apply-additive` and `--branch` together always fails. `save_registry` dirties the tracked `contracts/drift/gharchive.yml`, then `branch()` refuses the dirty tree (exit 2).
   Fix: when `--branch` is given, put the learned additions on the branch (`learn(..., ("learn", "alias_source", "review"))`) and skip the direct save, or reject the flag combination up front.

8. **should-fix**, `evals/drift/README.md:37-38`. The README overstates what the gate did. It says the gate "rejected the decoy pairs", but `aliases_rejected` is empty for every swap case. The decoy pairs were dropped by `decide()` ("not an unread new path") and never reached the gate.
   Fix: "code refused the decoy pairs before the gate (no such new path); the gate itself rejected none in this eval."

9. **nit**, `tests/test_read_paths.py:103-133`. The static cross-check compares only leaf names, so a new read of, say, `payload.pull_request.id` passes because the leaf `id` is listed. Subscripts are matched only on `rec`. The tracing test does fail on an unlisted read in a branch it reaches, and the parser uses no `.items()`, `dict()` or `**` on records that `Tracked` would miss.
   Fix: build dotted paths for the simple `_dict(x.get(..))` chains, or document the static check as a leaf-only check.

10. **nit**, `triage.py:160-168`. Key paths come from the data. GH Archive keys are schema names, but nothing guarantees it.
    Fix: before sending, replace any path segment not matching `^[A-Za-z_][A-Za-z0-9_]*(\[\])?$` with a placeholder. This keeps "never values" true by construction.

11. **nit**, `triage.py:196-197`. `collect()` seeds the "before" shapes only from run hours. A removal already present in the first run hour, or a one-hour `--file` run, gives no `missing_read`.
    Fix: seed from the fixture hours (and the previous kept hour) of the same era.

12. **nit**, `triage.py:713`. `PROTECTED` is compared case-sensitively. On Windows, `Main` collides with `main`.
    Fix: compare `name.casefold()`.

## Verdict
No blockers. Fix 1, 2, 6, 7 and 8, and 3 and 4 (by code or by a stated limitation), then rerun the chaos eval and update `results.json`, the README and ADR-100 before the gate. Findings 5 and 9 to 12 are optional.

## Fixes applied (attempt 1)
- Array or malformed pair paths: `Alias` validation failure is now a note on the finding,
  not a crash (test `test_array_pair_is_a_note_not_a_crash`).
- Era break: confirmed only with at least one later hour that has the event type; the eval's
  era-break cases now have a later hour (`- []` step); test for the no-later-hour case.
- `branch()`: returns to a detached HEAD (CI checkouts), deletes the branch after a failed
  commit, refuses protected names case-insensitively. The CLI writes the branch before
  `--apply-additive` touches the registry, so the two flags work together.
- README: the decoy pairs are dropped by code before the gate (claim corrected).
- Stated as limits in README and ADR-100: paths deeper than 3 levels, gate hours = run plus
  fixtures, no "field comes back" eval case.
- Chaos eval rerun; `results.json`, README and ADR-100 updated from it.
