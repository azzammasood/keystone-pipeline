#!/usr/bin/env bash
# On-call triage (F5, ADR-099): runs in a workflow's `oncall` job after a job of the same run
# failed. For each failed job of this attempt (at most 3) it downloads the job's masked log
# (complete once that job has ended), runs `keystone oncall triage` and adds the notes as one
# comment on the issue `failure-issue.sh` opened ("[keystone] <workflow> workflow failing").
# Best effort: the job is continue-on-error and every step here tolerates failure, so triage
# can never hide or replace the failure it describes. Needs GH_TOKEN with actions: read and
# issues: write; GROQ_API_KEY / OPENROUTER_API_KEY are optional (no key: signatures only).
set -uo pipefail

repo="$GITHUB_REPOSITORY"
title="[keystone] ${GITHUB_WORKFLOW} workflow failing"
dir=$(mktemp -d)
note="$dir/note.md"
: > "$note"

jobs=$(gh api "repos/$repo/actions/runs/$GITHUB_RUN_ID/attempts/$GITHUB_RUN_ATTEMPT/jobs" \
  --paginate --jq '.jobs[] | select(.conclusion == "failure") | "\(.id)\t\(.name)"' \
  | awk 'NR <= 3') || jobs=""
if [ -z "$jobs" ]; then
  echo "::notice::oncall: no failed job found in this attempt; nothing to triage"
  exit 0
fi

while IFS=$'\t' read -r id name; do
  [ -n "$id" ] || continue
  log="$dir/$id.log"
  # The log can answer 404 for a few seconds after its job ends: three tries.
  for try in 1 2 3; do
    if gh api "repos/$repo/actions/jobs/$id/logs" > "$log" && [ -s "$log" ]; then
      break
    fi
    : > "$log"
    [ "$try" -lt 3 ] && sleep 15
  done
  if [ ! -s "$log" ]; then
    printf '### On-call triage: %s\n\nThe job log could not be downloaded; no triage.\n\n' "$name" >> "$note"
    continue
  fi
  if uv run --frozen keystone oncall triage --log "$log" --job "$name" --out "$dir/$id.md"; then
    cat "$dir/$id.md" >> "$note"
    echo >> "$note"
  else
    printf '### On-call triage: %s\n\nTriage failed to run; read the job log.\n\n' "$name" >> "$note"
  fi
done <<< "$jobs"

cat "$note" >> "${GITHUB_STEP_SUMMARY:-/dev/null}"

number=$(gh issue list --repo "$repo" --state open --limit 100 \
  --search "in:title \"${title}\"" --json number,title \
  --jq "map(select(.title == \"${title}\")) | .[0].number // empty") || number=""
if [ -z "$number" ]; then
  echo "::warning::oncall: no open issue titled '${title}'; the note is in the run summary only"
  exit 0
fi
gh issue comment "$number" --repo "$repo" --body-file "$note" \
  || echo "::warning::oncall: could not comment on issue #${number}"
