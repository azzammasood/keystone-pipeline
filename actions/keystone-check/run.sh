#!/usr/bin/env bash
# keystone-check (ADR-095). Inputs arrive as KC_* environment variables (never interpolated
# into the script). Writes the table to the job summary, comments on same-repository pull
# requests, and exits non-zero only when `.keystone.yml` says `mode: fail` and a rule matched.
set -euo pipefail

project="$(cd "$GITHUB_ACTION_PATH/../.." && pwd)"
ks() { uv run --quiet --frozen --project "$project" keystone "$@"; }
work="${RUNNER_TEMP:-/tmp}/keystone-check"
mkdir -p "$work"

# 1. Which lockfiles
files=()
if [ "${KC_FULL:-false}" != "true" ]; then
  if [ -z "${KC_BASE:-}" ]; then
    echo "keystone-check: no base-ref (not a pull request) and full is not 'true'" >&2
    exit 1
  fi
  # a shallow checkout lacks the base: fetch it, or every dependency would look added
  git cat-file -e "$KC_BASE^{commit}" 2>/dev/null || git fetch --no-tags --depth=1 origin "$KC_BASE"
fi
if [ -n "${KC_LOCKFILES:-}" ]; then
  while IFS= read -r f; do [ -n "$f" ] && files+=("$f"); done <<< "$KC_LOCKFILES"
elif [ "${KC_FULL:-false}" != "true" ]; then
  while IFS= read -r f; do
    case "$(basename "$f")" in
      requirements*.txt|poetry.lock|uv.lock|package-lock.json|npm-shrinkwrap.json|pnpm-lock.yaml|go.sum)
        [ -f "$f" ] && files+=("$f") ;;
    esac
  done < <(git diff --name-only "$KC_BASE" HEAD)
fi
if [ ${#files[@]} -eq 0 ]; then
  echo "keystone-check: no lockfile changed" | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
  echo "flagged=0" >> "${GITHUB_OUTPUT:-/dev/null}"
  exit 0
fi

# 2. The query pack
pack="${KC_PACK:-}"
note=""
if [ -z "$pack" ]; then
  pack="$work/pack"
  if ! ks mcp fetch-pack --out "$pack" 2> "$work/fetch.err"; then
    cat "$work/fetch.err" >&2
    note="The published query pack could not be fetched ($(tail -n1 "$work/fetch.err")); the table lists the changes without signals."
  fi
fi

# 3. The check (exit status kept for the end)
args=(mcp check "${files[@]}" --pack "$pack" --policy "${KC_POLICY:-.keystone.yml}"
      --markdown "$work/table.md" --json "$work/rows.json")
if [ "${KC_FULL:-false}" = "true" ]; then args+=(--full); else args+=(--base "$KC_BASE"); fi
[ -n "$note" ] && args+=(--pack-note "$note")
status=0
ks "${args[@]}" || status=$?
if [ ! -f "$work/table.md" ]; then exit "$status"; fi
cat "$work/table.md" >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
echo "flagged=$(grep -o '"flagged": [0-9]*' "$work/rows.json" | grep -o '[0-9]*$')" >> "${GITHUB_OUTPUT:-/dev/null}"

# 4. The comment: same-repository pull requests only (a fork's token cannot, and should not)
if [ "${KC_COMMENT:-true}" = "true" ] && [ "${KC_EVENT:-}" = "pull_request" ] \
   && [ -n "${KC_PR:-}" ] && [ "${KC_HEAD_REPO:-}" = "${GITHUB_REPOSITORY:-}" ]; then
  existing=$(gh api "repos/$GITHUB_REPOSITORY/issues/$KC_PR/comments" --paginate \
    --jq '.[] | select(.user.login == "github-actions[bot]" and (.body | startswith("<!-- keystone-check -->"))) | .id' | head -n1)
  if [ -n "$existing" ]; then
    gh api -X PATCH "repos/$GITHUB_REPOSITORY/issues/comments/$existing" -F "body=@$work/table.md" >/dev/null
  else
    gh api "repos/$GITHUB_REPOSITORY/issues/$KC_PR/comments" -F "body=@$work/table.md" >/dev/null
  fi
fi
exit "$status"
