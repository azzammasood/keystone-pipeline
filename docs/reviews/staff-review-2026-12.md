# Staff-level review (2026-12-03)

Scope: the whole backend after Phase 10 and ADR-089, read as a reviewer would before sign-off:
fetch politeness, privacy, CI and storage, the score and its backtest, the lineage tooling.
Phase reviews (`phase-0.md` to `phase-10.md`) are not repeated here.

## Fixed in this review

1. **robots.txt redirects were not followed (correctness, politeness).** `PoliteClient` never
   follows redirects, so a 3xx on `/robots.txt` was parsed from the redirect's own body: no
   rules, so every path was allowed. RFC 9309 (2.3.1.2) asks crawlers to follow at least five
   redirects. Now up to five are followed; more counts as unavailable (allow), and a 3xx with
   no `Location` is treated like a 4xx. Tests: `test_robots_redirect_is_followed`,
   `test_robots_redirect_loop_counts_as_unavailable` (ADR-090).
2. **`lineage collect` could strand events.** When the canonicalise or write step failed and the
   Spark or Flink writer had already started a new `.jsonl`, the frozen `.collecting` file could
   not be renamed back and no later run read it. Collect now picks up leftover `.collecting`
   files first. Test: `test_collect_picks_up_a_stranded_frozen_file`.
3. **Two broken line continuations in workflows** (`ci.yml` metadata step, `ingest.yml`
   guard): a backslash-newline had been collapsed into a run of spaces. Harmless to bash, but
   unreadable in review and one edit away from a real break. Restored.

## Follow-up (same day, ADR-091)

The owner asked for all five open points below to be fixed:

- Validity: the backtest now reports its outcomes against chance and says what it cannot show;
  README states the score is not validated. More incidents need new backfills (not done: the
  owner's minimum-data decision).
- OSV in backtests: publish uploads `score-inputs` (mapping and OSV only); the backtest reads it.
- Survivor bias: every score export carries `limitations` (envelope 1.2).
- Secret reuse: the data cache uses `KEYSTONE_ACTOR_DATA_KEY` with an HMAC tag; one-time
  legacy read with the salt.
- Visibility: `CLAUDE.md` now says the repository is public since 2026-10-21.

## Second pass (ADR-092)

Fixed: faker.js resolved by id from GH Archive; old cache format removed; a daily dependency
audit; Maven Central retries in the image builds; the policy that the score is never tuned to
the incidents is written down.

Still open, with reasons:

- **The score ranks the scored incidents low** (event-stream 9.6th, xz 4.0th percentile). This
  is reported, not fixed: tuning to these cases would overfit. A `score_v2` needs a labelled set
  chosen in advance and more history, which the minimum-data decision rules out for now.
- **Branch protection** (owner): `main` requires no checks, so auto-merge does not wait for CI.
- **Per-actor release assets** (`actor-data.sh`) are encrypted without a MAC. Only workflows of
  this repository can write release assets, so tampering needs write access already; adding a
  tag would mean re-uploading all 78 chunks' assets. Left as is, noted here.

## Third pass (2026-12-05, ADR-093)

Fixed: required checks on `main` (owner asked); the brief's numbers must be attributed to the
repository named in their sentence; coverage measured (72%) with a CI floor of 70%.

Considered and left as designed: per-repository daily counts (`human_events`,
`human_actors`) are published even when one person did the work. The project publishes at
repository level and withholds the top-actor share below 3 actors (ADR-081); suppressing small
counts too would blank every repository-day with fewer than 3 human actors, which is exactly
where fragility signals live. Revisit if the site ever shows
daily counts per repository.

## Open at the time of the review

These needed an owner decision or a new score version; none was a silent defect.

- **The score has no demonstrated predictive validity.** The backtest flags none of the three
  incidents (event-stream at the 18th percentile, xz at the 4th, colors-faker not scored), and
  three cases cannot support any claim either way. The README and `docs/backtest.md` already say
  "signals only" and report misses as misses; keep it that way and do not describe the radar as
  an early-warning system. A credible next step is a larger labelled set (for example OSV
  `MAL-` records plus known maintainer handovers) and a reported base rate, as `score_v2`.
- **Backtests run without OSV** ("Inputs: OSV no"), so the vulnerabilities component (15% of
  the weight) is unavailable in every backtested cut and the rest is reweighted. A reviewer
  will ask whether live and backtest scores are comparable; they are not, by construction.
- **Selection from today's state.** The critical set, the package-to-repo mapping and OSV
  severities are today's snapshot (documented in `docs/backtest.md`). Repositories that were
  critical in 2018 and later deleted or renamed away cannot appear, which biases the backtest
  towards survivors. Already disclosed; worth one sentence on the site as well.
- **One secret, two jobs.** `KEYSTONE_ACTOR_SALT` keys the actor HMAC and is also the passphrase
  of the encrypted data cache (`.github/scripts/data-cache.sh`). A leak of either use exposes
  both, and rotating the salt re-keys every actor key. The cache also uses AES-CBC without a
  MAC, so tampering is not detected (only main-branch runs can write that cache, which limits
  the risk). A separate `KEYSTONE_CACHE_KEY` secret and an authenticated format (`age`, or an
  HMAC over the blob) would fix both; it needs the owner to add a secret, and a one-time
  migration that unpacks with the old key.
- **Repository visibility wording.** `CLAUDE.md` says the repository stays private until the
  owner says otherwise, while workflow comments reason about "the repository is public". The
  encryption is right either way; the comments should state which is true today.
