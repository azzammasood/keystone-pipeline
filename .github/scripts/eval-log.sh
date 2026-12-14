#!/usr/bin/env bash
# Eval history on the orphan data branch `eval-log` (ADR-101), so the 7-day health score and the
# "passed before, fails now" check see earlier runs. Holds the eval rows (Parquet), the eval
# workflow's call ledger (no prompts, no answers) and its (model, prompt) cache of accepted
# outputs (golden questions and model output about invented or public packages; no people).
# Never main, never a force push: a rejected push fetches, rebases once more and, if the rebase
# fails, aborts it and stops (exit 1).
# Usage: eval-log.sh pull|push DATA_DIR   (remote: EVAL_LOG_REMOTE, else HTTPS with GH_TOKEN)
set -euo pipefail
mode=${1:?pull or push}
data=${2:?data dir}
branch=eval-log
cap_mb=${EVAL_LOG_CAP_MB:-50}
if [ -n "${EVAL_LOG_REMOTE:-}" ]; then
  url=$EVAL_LOG_REMOTE
else
  : "${GH_TOKEN:?GH_TOKEN is not set}" "${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is not set}"
  url="https://x-access-token:${GH_TOKEN}@github.com/${GITHUB_REPOSITORY}.git"
fi
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
git -C "$work" init -q
git -C "$work" config user.name "github-actions[bot]"
git -C "$work" config user.email "41898282+github-actions[bot]@users.noreply.github.com"
# Exit 2 from ls-remote: the branch does not exist yet (first run). Any other failure stops:
# treating a network error as "no history" would close the notices issue and reset budgets.
set +e
git ls-remote --exit-code --heads "$url" "$branch" > /dev/null 2>&1
found=$?
set -e
if [ "$found" -eq 0 ]; then
  git -C "$work" fetch -q "$url" "$branch"
  git -C "$work" checkout -q -B "$branch" FETCH_HEAD
elif [ "$found" -eq 2 ]; then
  git -C "$work" checkout -q --orphan "$branch"
else
  echo "::error::could not reach the eval-log branch (ls-remote exit $found)"
  exit 1
fi
paths=(llm/calls llm/cache/eval silver/llm/eval_items)

case "$mode" in
  pull)
    for p in "${paths[@]}"; do
      if [ -d "$work/$p" ]; then mkdir -p "$data/$p" && cp -R "$work/$p/." "$data/$p/"; fi
    done
    echo "eval-log: pulled into $data"
    ;;
  push)
    # retention: ledger days and eval rows older than EVAL_LOG_KEEP_DAYS (default 120) are
    # dropped; the warehouse keeps what publish already landed
    cutoff=$(date -u -d "${EVAL_LOG_KEEP_DAYS:-120} days ago" +%Y%m%d)
    for f in "$data"/llm/calls/*.jsonl "$data"/silver/llm/eval_items/2*.parquet; do
      [ -e "$f" ] || continue
      d=$(basename "$f" | tr -d '-' | cut -c1-8)
      if [[ "$d" =~ ^[0-9]{8}$ ]] && [ "$d" -lt "$cutoff" ]; then rm -f "$f"; fi
    done
    for p in "${paths[@]}"; do
      rm -rf "${work:?}/$p"
      if [ -d "$data/$p" ]; then mkdir -p "$work/$p" && cp -R "$data/$p/." "$work/$p/"; fi
    done
    bytes=$(find "$work" -path "$work/.git" -prune -o -type f -printf '%s\n' | awk '{s += $1} END {print s + 0}')
    if [ "$bytes" -gt $((cap_mb * 1000000)) ]; then
      echo "::error::eval log is $bytes bytes, over the ${cap_mb} MB cap; nothing pushed"
      exit 1
    fi
    git -C "$work" add -A
    if git -C "$work" diff --cached --quiet; then
      echo "eval-log: no change ($bytes bytes)"
      exit 0
    fi
    git -C "$work" commit -q -m "data: eval log $(date -u +%F) ($bytes bytes)"
    for attempt in 1 2 3; do
      if git -C "$work" push -q "$url" "HEAD:refs/heads/$branch"; then
        echo "eval-log: pushed $bytes bytes"
        exit 0
      fi
      echo "eval-log: push rejected (attempt $attempt); rebasing on the remote branch"
      git -C "$work" fetch -q "$url" "$branch"
      if ! git -C "$work" rebase -q FETCH_HEAD; then
        git -C "$work" rebase --abort
        echo "::error::eval-log rebase failed; aborted, nothing pushed"
        exit 1
      fi
    done
    echo "::error::eval-log push failed three times"
    exit 1
    ;;
  *)
    echo "usage: $0 pull|push DATA_DIR" >&2
    exit 2
    ;;
esac
