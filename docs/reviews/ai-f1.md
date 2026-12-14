# Review: F1 dependency gate (MCP server + keystone-check Action, ADR-095)

- Date: 2026-12-13. Reviewer: independent subagent, fresh context.
- Scope: `git diff origin/main` (last commit + staged): `src/keystone/gate/`,
  `actions/keystone-check/`, `.keystone.yml`, the `keystone-check` job in `ci.yml`,
  `config/policy.yml`, `tests/test_gate*.py`, the fixture pack and lockfiles.
- Ran: `uv run pytest tests/test_gate.py tests/test_gate_mcp.py -q`: 35 passed. Small probes of
  the parsers and `parse_package` (results quoted below).
- Checked and fine: `export/querypack.py` unchanged; `canonical_package_key` matches
  `dbt/macros/pypi_normalize.sql` (PyPI PEP 503, NuGet lower, else as is) in Python and in both
  SQL views (`substr` offsets 6/7 are right); every query binds parameters, pack table names are
  regex-checked, file paths use `Path(...).name` and the literal is quote-escaped, so the
  manifest cannot inject SQL or escape the pack directory; the polite client never follows
  redirects, so the token goes only to api.github.com and the redirect host is allow-listed;
  Typer's `pretty_exceptions_show_locals` is off by default (0.27.3), so the token is not
  printed in a traceback; inputs reach `run.sh` as env vars only; `pull_request` (not
  `_target`), job permissions minimal, fork PRs skip the comment; `git diff A B` between two
  depth-1 commits works (tree diff, no merge base); `gh api -F body=@file` reads the file;
  tool annotations read-only; wording says "signals", no predictions; no per-person columns.

## Findings

1. **medium: shared DuckDB connection used from several threads.** `src/keystone/gate/pack.py:175-178`
   with `server.py:113-159`. MCPServer runs sync tools via `anyio.to_thread.run_sync`
   (`mcp/server/mcpserver/utilities/func_metadata.py:164`), so two concurrent tool calls share
   `self.con`; `con.execute` returns the connection itself, so one call's `fetchall` can read
   the other's result (wrong rows, not just an error). Fix: a `threading.Lock` around `_rows`,
   or `self.con.cursor()` per call.

2. **medium: base not fetched when `lockfiles` is given, and a failed `git show` is silent.**
   `actions/keystone-check/run.sh:14-15,21` and `src/keystone/gate/cli.py:47-51`. The
   `git fetch` of the base runs only in the auto-detect branch; with an explicit `lockfiles`
   input on a depth-1 checkout, `_git_show` fails and returns `""`, so every dependency is
   reported as "added" with no warning. Fix: fetch the base whenever `full` is not true; in
   `_git_show` return `""` only when the path is absent at the ref (`git cat-file -e ref:path`
   fails while `ref^{commit}` exists) and raise otherwise.

3. **medium: "open" advisories include fixed ones, and the default policy flags them.**
   `src/keystone/gate/pack.py:220-227,301-313`, `check.py:62-66`, `.keystone.yml:8`. "Open" is
   "not withdrawn", so any package with a long-fixed critical CVE (most mature packages) gets
   "1 open critical advisory" in the PR comment, whatever version is pinned. That reads as a
   current finding and makes the default warn noisy. Fix: call them "advisories on record"
   (not "open"), or count only `NOT has_fixed` for the policy rule (the `without_fix` column
   exists), and keep VERSIONS_NOTE next to the number, not only in the footer.

4. **medium: `fetch-pack --out DIR` deletes the whole directory.** `src/keystone/gate/fetch.py:121`
   (`shutil.rmtree(out)`), also `staging` beside it (`:82`). A user passing `--out .` or a
   directory holding other files loses them; `out.with_name` also raises for `.`. Fix: refuse an
   `out` that exists and has no `querypack.json`, or replace only the manifest's files.

5. **medium: go.sum `/go.mod` lines counted as dependency versions.** `src/keystone/gate/lockfiles.py:46,238-246`.
   go.sum lists hash-only `/go.mod` entries for every version in the module graph; they are
   yielded as versions, so a bump in an unrelated graph shows a module as "changed" and the
   table lists versions that are not built. Probe: `v1.0.0 h1:` -> plus `v0.9.0/go.mod` gave
   `changed (v0.9.0, v1.0.0)`. Fix: skip lines with the `/go.mod` suffix (keep only module
   zip hashes), keep the caveat.

6. **low: PR comment can be hijacked or break the step.** `actions/keystone-check/run.sh:60-61`.
   Any comment starting with the marker is selected; a PATCH on another user's comment gets
   403 and `set -e` fails the job. Fix: add `select(.user.login == "github-actions[bot]")`
   (or the token's login) to the jq filter.

7. **low: requirements edge cases lose a pin or refuse a file.** `src/keystone/gate/lockfiles.py:120`,
   `cli.py:76`. `requests==2.0\t# c` -> version None (only `" #"` is stripped); a UTF-8 BOM
   makes the first line "not understood"; `foo==1.*` is kept as version `1.*`. Fix: strip
   comments with `re.split(r"\s#", ...)`, read with `utf-8-sig`, treat a `*` pin as unpinned.

8. **low: `parse_package` mishandles `eco:@scope/name` and aliases.** `src/keystone/gate/pack.py:90-93`.
   `/` is tried before `:`, so `npm:@scope/pkg` -> key `npm:@scope/pkg`; `golang/...` is not
   mapped to `Go` (only in purls). Fix: split on the first of `:`/`/` that occurs first; map
   the purl aliases in `canonical` too.

9. **low: `@` in attacker-controlled cells can mention.** `src/keystone/gate/check.py:122-124,150`.
   Versions (e.g. npm v1 alias `npm:@scope/x@1`) and errors go into unquoted cells; `_cell`
   escapes `|` and `<` but not `@`, `[`, `]`. Same-repo PRs only, so impact is small. Fix: wrap
   the change cell in backticks or escape `@` (`@​`) and brackets.

10. **low: database errors are not tool errors.** `src/keystone/gate/server.py:182-188,136-153`.
    `_safe` maps only `ValueError`; `scan_lockfile`/`diff_lockfiles` call `pack.summary` outside
    it, and a `duckdb.Error` (e.g. a pack missing a column) surfaces as an internal error. A
    manifest table named `pkg`/`bridge`/`vuln` also collides with the derived views
    (`pack.py:122-126`) as a raw DuckDB error. Fix: catch `duckdb.Error` in `_safe`, wrap the
    summaries, refuse reserved table names with `PackError`.

11. **low: policy `ignore` typo crashes with a traceback.** `src/keystone/gate/check.py:93`.
    `parse_package` raises `ValueError` for an entry without `/` or `:`; validate `ignore` in the
    pydantic model so the error names `.keystone.yml`.

## Verdict

No high findings; nothing breaks a hard rule (privacy, wording, $0, robots, eras). Fix 1-5
before the gate (1 and 2 return wrong rows silently; 3 is a wording/noise issue visible on
every PR; 4 is a destructive default for a user path; 5 inflates go.sum diffs), with tests for
the concurrent call, the explicit-lockfiles base, and the go.sum `/go.mod` case. 6-11 are cheap
and can ride along.

## Fixes (attempt 1)
1. `Pack._rows` holds a lock: one query at a time on the shared connection.
2. `run.sh` fetches the base whenever `full` is not true; `keystone mcp check --base` refuses a
   base that is not a commit here and returns "" only when the file is absent at the base.
3. The policy rule counts critical/high advisories that name no fix release
   (`critical_without_fix`); the table shows "with no fix listed"; the open note says "open"
   means not withdrawn.
4. `fetch-pack` resolves `--out` and refuses an existing directory that is not a query pack.
5. go.sum `/go.mod`-only lines are skipped.
6. The comment to update must be the bot's own.
7. Requirements: `\s#` comments, a leading BOM is dropped (and files are read as `utf-8-sig`),
   `==1.*` is unpinned.
8. `parse_package` splits on the first separator; `golang`, `cargo`, `pip` aliases map.
9. Table cells escape markdown, mention and HTML characters.
10. `duckdb.Error` becomes a tool error, summaries in `scan_lockfile`/`diff_lockfiles` run
    inside it, and manifest tables named like the derived views are refused.
11. `ignore` entries are validated by the policy model.

Regression tests added in `tests/test_gate.py` and `tests/test_gate_mcp.py` (38 passing).
Verdict after fixes: clean.
