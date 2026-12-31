#!/usr/bin/env bash
# Run from the model checkout, with historical-data in a separate Git checkout.
set -euo pipefail

history="${1:?expected historical-data checkout}"
days="${2:-1}"
day="${3:-$(TZ=America/New_York date +%F)}"
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT
# shellcheck source=scripts/report_market_inputs.sh
source scripts/report_market_inputs.sh
capture_report_markets "$scratch" "$day"
capture_report_props "$scratch" "$day" nba nfl
v3=forecasts/opportunity_rate_v3_shadow.sqlite.gz
db="$scratch/v3.sqlite"

git -C "$history" config user.name 'github-actions[bot]'
git -C "$history" config user.email '41898282+github-actions[bot]@users.noreply.github.com'

refresh_morning_v3() {
  rm -f "$db" "$db-wal" "$db-shm"
  if [ -s "$history/$v3" ]; then
    gzip -dc "$history/$v3" > "$db" || return
  fi
  # A slow model refresh must not prevent publishing newly captured markets.
  timeout 720s python -m scripts.run_opportunity_rate_v3_shadow \
    --data-root "$history/data" --archive "$db" --days "$days" || return
  gzip -n -9 -c "$db" > "$scratch/v3.sqlite.gz" || return
  mkdir -p "$history/forecasts" || return
  mv "$scratch/v3.sqlite.gz" "$history/$v3"
}

stage() {
  printf '[%s] Daily report attempt %s · %s (%ss elapsed)\n' \
    "$(date -u +%FT%TZ)" "$attempt" "$*" "$SECONDS"
}

for attempt in 1 2 3 4; do
  stage "fetch historical-data"
  if git -C "$history" fetch origin historical-data; then
    # Start with the newest lineups, inactive lists, v3/v4 and market archive.
    # Retry the build (not only the push) when another publisher wins the race.
    git -C "$history" reset --hard FETCH_HEAD
    paths=()
    stage "generate and grade morning v3"
    if refresh_morning_v3; then
      paths+=("$v3")
    else
      echo "::warning::Morning v3 refresh failed; retained archive will be used for reports."
    fi
    stage "merge fresh market snapshots"
    merge_report_markets "$history" "$scratch"
    merge_report_props "$history" "$scratch"
    if [ -s "$history/$PROPLINE_ARCHIVE" ]; then
      paths+=("$PROPLINE_ARCHIVE")
    fi
    if [ -s "$history/$MARKET_ARCHIVE" ]; then
      paths+=("$MARKET_ARCHIVE")
    fi
    # One failed league render must not block the other league or durable inputs.
    for league in nba nfl; do
      report_args=(--root "$history" --date "$day" --league "$league")
      if [ "$league" = nfl ]; then
        report_args+=(--archive-nfl-weather)
      fi
      stage "render $league report"
      if python -m scripts.export_daily_reports "${report_args[@]}"; then
        paths+=("reports/today_${league}.md")
        if [ "$league" = nfl ] && [ -s "$history/$NFL_WEATHER_ARCHIVE" ]; then
          paths+=("$NFL_WEATHER_ARCHIVE")
        fi
      else
        echo "::warning::Could not export the $league mobile report."
      fi
    done
    if [ "${#paths[@]}" -eq 0 ]; then
      exit 0
    fi
    git -C "$history" add -f -- "${paths[@]}"
    if git -C "$history" diff --cached --quiet -- "${paths[@]}"; then
      exit 0
    fi
    git -C "$history" commit --only -m "Refresh NBA v3 shadow archive and mobile reports (${GITHUB_RUN_ID:-manual})" -- "${paths[@]}"
    stage "push archive and reports"
    if git -C "$history" push origin HEAD:historical-data; then
      stage "publish complete"
      exit 0
    fi
  fi
  if [ "$attempt" -lt 4 ]; then
    sleep "$((attempt * 2))"
  fi
done
echo "::error::Could not publish base mobile reports after four attempts."
exit 1
