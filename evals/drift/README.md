# Chaos eval: drift triage (F6, ADR-100)

Run: `KEYSTONE_ACTOR_SALT=... uv run keystone parse chaos-eval` (writes `results.json`).

## Method
- **Cases** (`cases.yml`): 14 synthetic changes to the committed fixture hours
  (`tests/fixtures/gharchive`, eras E0 to E3): 6 renames, 2 moves (new parent), 4 removals
  (2 of them across two event types, at one hour and at two hours) and 2 new unread fields.
  Each case parses the fixture hour clean as the earlier hour, then writes each step's
  mutations (cumulative) as later hours. Every other fixture hour is the no-regression set.
- **Real code:** findings (registry drift plus missing read paths), code's rules, the
  no-regression gate and the era-break check are the shipped functions, unchanged. The eval
  uses `min_events=1` because a fixture hour holds about 3 events per type (CLI default: 20).
- **Mocked models** (no live model is called):
  - `oracle` labels every finding from the case's truth: the best code can do;
  - `swap` pairs each rename with the wrong path (the other rename, or a decoy path);
  - `all_additive` calls everything additive (a lazy or broken model);
  - `none` is code's rules alone.
- **Scores:** renames recovered (the expected alias accepted by the gate), hours restored
  (the mutated hour re-parses to exactly the clean hour's rows), wrong aliases accepted,
  removals flagged as suspected era breaks, era-break verdicts (confirmed or not, as
  expected), additions learned, unsafe learns (a renamed field or its parent learned as
  additive), and false findings when a clean hour follows itself.

## Results (mocked models; measured 2026-12-13, `results.json`)
| Mock | Renames recovered | Hours restored | Wrong aliases accepted | Removals flagged | Era-break verdicts | Additions learned | Unsafe learns |
| --- | --- | --- | --- | --- | --- | --- | --- |
| oracle | 9/9 | 8/8 | 0 | 4/4 | 4/4 | 2/2 | 0 |
| swap | 0/9 | 0/8 | 2 | 4/4 | 4/4 | 2/2 | 0 |
| all_additive | 0/9 | 0/8 | 0 | 4/4 | 4/4 | 2/2 | 0 |
| none | 0/9 | 0/8 | 0 | 4/4 | 4/4 | 2/2 | 0 |

Clean hours followed by themselves: 0 findings in 7 runs.

## What this shows and what it does not
- Removals, era-break verdicts and additions do not depend on the model: code finds them.
- Renames need a model's pairing; the gate accepted every correct pair. Decoy pairs never
  reached the gate: code drops a pair that is not a new unread path of the same event type
  with fitting JSON types. The gate **accepted 2 wrong aliases** in the case where two read fields of the same
  JSON type were renamed together and the mock swapped them: filling an empty value with a
  value of the right type changes nothing else, so the gate cannot tell. That is why every
  alias is a reviewed change (a branch, then a PR), never applied to main directly.
- A lazy model costs recoveries but no safety: nothing next to a missing read path is
  learned as additive.
- Limits: read paths deeper than the registry's 3 levels (the issue and pull-request
  author `id` and `login`) are seen only as their parent dict; the gate re-parses the run's
  hours and the fixture hours, not every kept hour on disk; no case has a removed field come
  back (mutations are cumulative), so that branch of the era-break check is unit-tested only.
- These are not a real model's numbers. A live run needs the free chain and real drift;
  none has been measured.
