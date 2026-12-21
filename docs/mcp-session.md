# MCP session with the Keystone dependency gate

Recorded 2026-12-21 05:07 UTC by `python -m keystone.gate.record` (ADR-095): the official MCP SDK's stdio client starts `keystone mcp serve` on the published query pack, as a coding agent's host would, and makes the calls an agent makes before adding a dependency. A scripted client, not a language-model agent. Replies are shortened to 40 lines; nothing else is edited.

## Handshake

Server `keystone` 0.1.0, protocol 2025-11-25.

## Tools offered

- `package_signals` (read-only: True): Signals for one package (ecosystem as in OSV: PyPI, npm, Go, ...): its repositories, advisory counts, the radar's fragility, percentile, risk, top signals and reasons, the as-of date, era notes and caveats.
- `repo_signals` (read-only: True): Signals for one repository (owner/name, a github.com URL or the numeric id): radar row, mapped packages and the last months of activity, split by era and period.
- `open_vulns` (read-only: True): Open (not withdrawn) OSV advisories for a package, given as ecosystem/name (PyPI/requests) or a purl.
- `scan_lockfile` (read-only: True): Parse a lockfile locally (requirements, poetry, uv, npm, pnpm, gosum; sniffed when kind is omitted) and return one signal summary per dependency.
- `diff_lockfiles` (read-only: True): Compare two versions of one lockfile and return signals for the added or changed dependencies only (removed ones are not listed).
- `compare` (read-only: True): Side-by-side signals for the packages you name (ecosystem/name, at most 20), in your order. Keystone never suggests alternatives.

## Resources

- `keystone://semantic`: What each pack table and column means, and the glossary.
- `keystone://limitations`: The pack's as-of date, sources, privacy level and limitations.

`keystone://limitations`:

```json
{
 "as_of": "2026-12-20T00:00:00+00:00",
 "generated_at": "2026-12-20T13:26:42.672120+00:00",
 "dataset_version": "v1",
 "produced_by": {
  "profile": "free",
  "fallback": true,
  "run_id": "587eb144-50c0-49bf-a6e3-cecc0967aec4",
  "keystone_version": "0.1.0"
 },
 "sources": [
  {
   "name": "GH Archive",
   "url": "https://www.gharchive.org/"
  },
  {
   "name": "OSV",
   "url": "https://osv.dev/",
   "terms": "CC-BY 4.0 (osv.dev data license)"
  },
  {
   "name": "ecosyste.ms",
   "url": "https://ecosyste.ms/",
   "terms": "CC-BY-SA 4.0"
  }
 ],
 "privacy": {
  "level": "repository",
  "people": "aggregate-only"
 },
 "corrections": "https://github.com/azzammasood/keystone-pipeline/issues",
 "method": "https://github.com/azzammasood/keystone-pipeline/blob/main/docs/DECISIONS.md",
 "limitations": [
  "Signals, not predictions: a high fragility says the maintenance signals are thin, never that a project will be abandoned. Repository and package level only.",
  "Only repositories that a package maps to are included, at monthly grain.",
  "A month that spans a payload era break or a completeness-period boundary has one row per part; compare counts only within one period, and a versioned metric only within its own version (metric_version).",
  "Package-to-repository mappings and OSV severities are today's snapshot, not point-in-time.",
  "The pack lists advisories per package, not affected version ranges: check whether your pinned version is affected in the advisory itself."
 ],
 "tables": [
... (414 more lines)
```

## Signals for one package before adding it

`package_signals` with

```json
{
 "ecosystem": "PyPI",
 "name": "requests"
}
```

Reply (error: False):

```json
{
 "as_of": "2026-12-20T00:00:00+00:00",
 "method": "https://github.com/azzammasood/keystone-pipeline/blob/main/docs/DECISIONS.md",
 "rows": {
  "package_key": "PyPI/requests",
  "in_pack": true,
  "package": [
   {
    "package_key": "PyPI/requests",
    "ecosystem": "PyPI",
    "package_name": "requests",
    "purl": "pkg:pypi/requests",
    "vuln_count": 16,
    "malicious_vuln_count": 0,
    "withdrawn_vuln_count": 0
   }
  ],
  "repositories": [
   {
    "repo_full_name": "kennethreitz/requests",
    "repo_id": null,
    "repo_match": "not_seen",
    "confidence": "high",
    "mapping_source": "osv"
   },
   {
    "repo_full_name": "psf/requests",
    "repo_id": 1362490,
    "repo_match": "unique_name",
    "confidence": "high",
    "mapping_source": "osv"
   },
   {
    "repo_full_name": "requests/requests",
    "repo_id": null,
    "repo_match": "not_seen",
    "confidence": "high",
    "mapping_source": "osv"
   }
  ],
... (67 more lines)
```

## Its open advisories

`open_vulns` with

```json
{
 "package": "PyPI/requests"
}
```

Reply (error: False):

```json
{
 "as_of": "2026-12-20T00:00:00+00:00",
 "method": "https://github.com/azzammasood/keystone-pipeline/blob/main/docs/DECISIONS.md",
 "rows": {
  "package_key": "PyPI/requests",
  "open_advisories": [
   {
    "vuln_id": "PYSEC-2026-1872",
    "package_key": "PyPI/requests",
    "published_at": "2026-07-07T16:02:54.151964+00:00",
    "modified_at": "2026-07-07T17:47:00.332079+00:00",
    "is_malicious": false,
    "severity_label": null,
    "has_fixed": true,
    "alias_count": 2
   },
   {
    "vuln_id": "PYSEC-2026-1873",
    "package_key": "PyPI/requests",
    "published_at": "2026-07-07T11:45:42.890131+00:00",
    "modified_at": "2026-07-07T17:46:36.762141+00:00",
    "is_malicious": false,
    "severity_label": null,
    "has_fixed": true,
    "alias_count": 2
   },
   {
    "vuln_id": "PYSEC-2026-2275",
    "package_key": "PyPI/requests",
    "published_at": "2026-03-25T17:16:52.970000+00:00",
    "modified_at": "2026-07-13T07:15:43.964902+00:00",
    "is_malicious": false,
    "severity_label": null,
    "has_fixed": true,
    "alias_count": 2
   },
   {
    "vuln_id": "GHSA-gc5v-m9x4-r6x2",
    "package_key": "PyPI/requests",
    "published_at": "2026-03-25T16:56:28+00:00",
... (137 more lines)
```

## Scan a whole lockfile

`scan_lockfile` with

```json
{
 "text": "requests==2.32.3\nurllib3==2.0.7\njinja2==3.1.4\npyyaml==6.0.2\n",
 "kind": "requirements"
}
```

Reply (error: False):

```json
{
 "kind": "requirements",
 "dependencies": 4,
 "as_of": "2026-12-20T00:00:00+00:00",
 "method": "https://github.com/azzammasood/keystone-pipeline/blob/main/docs/DECISIONS.md",
 "rows": [
  {
   "package_key": "PyPI/jinja2",
   "in_pack": true,
   "repositories": [
    "mitsuhiko/jinja2",
    "nautobot/nautobot",
    "pallets/jinja"
   ],
   "fragility": 68.0,
   "fragility_percentile": 73.1,
   "risk": 58.07,
   "score_version": "score_v1",
   "top_signals": [
    "concentration",
    "vulnerabilities",
    "contributor_churn"
   ],
   "open_advisories": 20,
   "critical": 0,
   "high": 3,
   "critical_without_fix": 0,
   "high_without_fix": 0,
   "malicious": 0,
   "without_fix": 0
  },
  {
   "package_key": "PyPI/pyyaml",
   "in_pack": false,
   "repositories": [],
   "fragility": null,
   "fragility_percentile": null,
   "risk": null,
   "score_version": null,
   "top_signals": [],
... (64 more lines)
```

## Only what a change adds or bumps

`diff_lockfiles` with

```json
{
 "old": "requests==2.31.0\nurllib3==2.0.7\n",
 "new": "requests==2.32.3\nurllib3==2.0.7\njinja2==3.1.4\npyyaml==6.0.2\n",
 "kind": "requirements"
}
```

Reply (error: False):

```json
{
 "kind": "requirements",
 "as_of": "2026-12-20T00:00:00+00:00",
 "method": "https://github.com/azzammasood/keystone-pipeline/blob/main/docs/DECISIONS.md",
 "rows": [
  {
   "change": "added",
   "old": [],
   "new": [
    "3.1.4"
   ],
   "package_key": "PyPI/jinja2",
   "in_pack": true,
   "repositories": [
    "mitsuhiko/jinja2",
    "nautobot/nautobot",
    "pallets/jinja"
   ],
   "fragility": 68.0,
   "fragility_percentile": 73.1,
   "risk": 58.07,
   "score_version": "score_v1",
   "top_signals": [
    "concentration",
    "vulnerabilities",
    "contributor_churn"
   ],
   "open_advisories": 20,
   "critical": 0,
   "high": 3,
   "critical_without_fix": 0,
   "high_without_fix": 0,
   "malicious": 0,
   "without_fix": 0
  },
  {
   "change": "added",
   "old": [],
   "new": [
    "6.0.2"
... (57 more lines)
```

## Two candidates side by side

`compare` with

```json
{
 "packages": [
  "PyPI/requests",
  "PyPI/httpx"
 ]
}
```

Reply (error: False):

```json
{
 "as_of": "2026-12-20T00:00:00+00:00",
 "method": "https://github.com/azzammasood/keystone-pipeline/blob/main/docs/DECISIONS.md",
 "rows": [
  {
   "package_key": "PyPI/requests",
   "in_pack": true,
   "repositories": [
    "kennethreitz/requests",
    "psf/requests",
    "requests/requests"
   ],
   "fragility": 73.97,
   "fragility_percentile": 87.3,
   "risk": 71.91,
   "score_version": "score_v1",
   "top_signals": [
    "concentration",
    "vulnerabilities",
    "contributor_churn"
   ],
   "open_advisories": 16,
   "critical": 0,
   "high": 1,
   "critical_without_fix": 0,
   "high_without_fix": 0,
   "malicious": 0,
   "without_fix": 0
  },
  {
   "package_key": "PyPI/httpx",
   "in_pack": false,
   "repositories": [],
   "fragility": null,
   "fragility_percentile": null,
   "risk": null,
   "score_version": null,
   "top_signals": [],
   "open_advisories": 0,
   "critical": 0,
... (16 more lines)
```

## Bad input is a clean tool error

`open_vulns` with

```json
{
 "package": "not a package"
}
```

Reply (error: True):

```json
"Error executing tool open_vulns: package 'not a package': give it as ecosystem/name, e.g. PyPI/requests"
```
