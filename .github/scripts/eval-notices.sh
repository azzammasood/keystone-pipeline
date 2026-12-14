#!/usr/bin/env bash
# One "[keystone] AI eval notices" issue (ADR-101), handled like failure-issue.sh: opened on the
# first notice, commented on while it stays open (the title is the key). When a run has no
# notice the open issue is closed with a comment, so it reflects the latest run.
# Usage: eval-notices.sh NOTICES_MD   (written by `keystone eval notices`; empty = nothing)
# Needs `issues: write` and GH_TOKEN.
set -euo pipefail
file=${1:?notices file}
title="[keystone] AI eval notices"
run_url="${GITHUB_SERVER_URL}/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}"
number=$(gh issue list --repo "$GITHUB_REPOSITORY" --state open --limit 100 \
  --search "in:title \"${title}\"" --json number,title \
  --jq "map(select(.title == \"${title}\")) | .[0].number // empty")

if [ ! -s "$file" ]; then
  if [ -n "$number" ]; then
    gh issue close "$number" --repo "$GITHUB_REPOSITORY" \
      --comment "Run ${run_url}: no regression, no suite below its floor, no silent probe model."
  fi
  echo "no eval notices"
  exit 0
fi
body="Run ${run_url} (${GITHUB_EVENT_NAME}, commit ${GITHUB_SHA}).

$(cat "$file")

Scores are signals about the language-model features, scored by code against the golden sets
in \`evals/\` (ADR-101). This issue closes itself after a run with no notice."
if [ -n "$number" ]; then
  gh issue comment "$number" --repo "$GITHUB_REPOSITORY" --body "$body"
else
  gh issue create --repo "$GITHUB_REPOSITORY" --title "$title" --body "$body"
fi
