#!/usr/bin/env bash
# Publish the daily run's committed inputs and immutable archives without overwriting
# snapshots written concurrently by pregame publishers.
set -euo pipefail
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${1:?expected historical-data checkout}"
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git add -A
player_archive=forecasts/forecast_archive.sqlite.gz
game_archive=forecasts/game_outcomes.sqlite.gz
test -s "$player_archive" || { echo "::error::Compressed player-prop archive missing."; exit 1; }
git add -f "$player_archive"
if git diff --cached --quiet; then
  echo "No historical data, forecast archive, or report changes."
  exit 0
fi
git commit -m "Refresh daily pregame forecasts (${RUN_ID:-${GITHUB_RUN_ID:-manual}})"

reconcile_archives() {
  local conflict archive kind
  conflict="$(git diff --name-only --diff-filter=U)" || return 1
  [[ -n "$conflict" ]] || return 1
  # Validate the entire conflict set before touching the index. Unexpected
  # conflicts fail safely rather than choosing one writer's version.
  while IFS= read -r archive; do
    case "$archive" in
      "$player_archive"|"$game_archive") ;;
      *) return 1 ;;
    esac
  done <<< "$conflict"
  while IFS= read -r archive; do
    kind=player
    [[ "$archive" != "$game_archive" ]] || kind=game
    echo "Reconciling concurrent $kind forecast archive changes: $archive"
    git show ":2:$archive" > "$scratch/upstream.gz" &&
      git show ":3:$archive" > "$scratch/incoming.gz" &&
      python "$script_dir/merge_forecast_archives.py" \
        "$scratch/upstream.gz" "$scratch/incoming.gz" "$archive" --archive-kind "$kind" &&
      git add -f -- "$archive" || return 1
  done <<< "$conflict"
  GIT_EDITOR=true git rebase --continue
}

for attempt in 1 2 3 4; do
  if git push origin HEAD:historical-data; then
    exit 0
  fi
  if [[ "$attempt" -eq 4 ]]; then
    break
  fi
  git fetch origin historical-data
  if ! git rebase FETCH_HEAD; then
    if ! reconcile_archives; then
      git rebase --abort
      echo "::error::Could not safely reconcile the daily forecast archives with historical-data."
      exit 1
    fi
  fi
  sleep "$((attempt * 2))"
done
echo "::error::Could not publish the daily forecast archives after four attempts."
exit 1
