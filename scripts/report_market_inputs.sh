#!/usr/bin/env bash
# Source in the model checkout / report publisher. A failed feed must not block reports.
MARKET_ARCHIVE=forecasts/espn_game_lines.json
NFL_WEATHER_ARCHIVE=forecasts/nfl_pregame_weather.json

capture_report_markets() {
  local scratch="$1" day="$2" league="${3:-}"
  local -a args=(--root "$scratch" --date "$day")
  if [ -n "$league" ]; then
    args+=(--league "$league")
  fi
  if ! python -m scripts.collect_espn_game_lines "${args[@]}"; then
    echo "::warning::ESPN market refresh unavailable; keeping saved pregame lines."
  fi
}

merge_report_markets() {
  local history="$1" scratch="$2"
  if [ -s "$scratch/$MARKET_ARCHIVE" ] &&
    ! python -m scripts.collect_espn_game_lines --root "$history" --merge-from "$scratch"; then
    echo "::warning::Could not merge this ESPN sweep; existing market archive was not replaced."
  fi
}
