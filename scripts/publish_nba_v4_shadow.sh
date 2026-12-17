#!/usr/bin/env bash
# Run in the model checkout with a separate historical-data checkout.
# Rebuild from the latest inputs on every push retry; never publish v2/v3 files.
set -euo pipefail

mode="${1:?expected pregame or daily}"
history="${2:?expected historical-data checkout}"
day="${3:-}"
if [ -z "$day" ]; then
  day="$(TZ=America/New_York date +%F)"
fi
case "$mode" in pregame|daily) ;; *) echo "Unknown v4 publication mode." >&2; exit 2 ;; esac

scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT
archive=forecasts/opportunity_rate_v4_shadow.sqlite.gz
database="$scratch/v4.sqlite"
v5_archive=forecasts/opportunity_rate_v5_shadow.sqlite.gz
v5="$scratch/v5.sqlite"
git -C "$history" config user.name 'github-actions[bot]'
git -C "$history" config user.email '41898282+github-actions[bot]@users.noreply.github.com'

for attempt in 1 2 3 4; do
  if git -C "$history" fetch origin historical-data; then
    git -C "$history" reset --hard FETCH_HEAD
    rm -f "$database" "$database-wal" "$database-shm" "$scratch/before.sqlite" "$scratch/v3.sqlite" "$scratch/lineups.sqlite"
    if [ -s "$history/$archive" ]; then
      gzip -dc "$history/$archive" > "$scratch/before.sqlite"
      cp "$scratch/before.sqlite" "$database"
    fi
    args=(--archive "$database" --data-root "$history/data")
    if [ "$mode" = pregame ]; then
      v3=forecasts/opportunity_rate_v3_shadow.sqlite.gz
      lineups=forecasts/nba_pregame_lineups.sqlite.gz
      if [ ! -s "$history/$v3" ] || [ ! -s "$history/$lineups" ]; then
        echo "v4 skipped: v3 pregame or lineup archive is not available."
        exit 0
      fi
      gzip -dc "$history/$v3" > "$scratch/v3.sqlite"
      gzip -dc "$history/$lineups" > "$scratch/lineups.sqlite"
      python -m scripts.run_opportunity_rate_v4_shadow "${args[@]}" \
        --v3-archive "$scratch/v3.sqlite" --lineups "$scratch/lineups.sqlite" --date "$day"
    elif [ -s "$database" ]; then
      if ! python -m scripts.run_opportunity_rate_v4_shadow "${args[@]}" --grade-only --date "$day"; then
        echo "::warning::v4 grades were not published. The scorecard will use the last valid archive."
        rm -f "$database"
      fi
    fi

    paths=()
    if [ -s "$database" ] && { [ ! -s "$scratch/before.sqlite" ] || ! cmp -s "$database" "$scratch/before.sqlite"; }; then
      gzip -n -9 -c "$database" > "$scratch/v4.sqlite.gz"
      mkdir -p "$history/forecasts"
      mv "$scratch/v4.sqlite.gz" "$history/$archive"
      paths+=("$archive")
    fi

    if [ "$mode" = daily ]; then
      rm -f "$v5" "$v5-wal" "$v5-shm"
      if [ -s "$history/$v5_archive" ]; then
        if gzip -dc "$history/$v5_archive" > "$v5" && python -m scripts.run_opportunity_rate_v5_shadow \
            --archive "$v5" --data-root "$history/data" --grade-only --date "$day"; then
          if ! gzip -dc "$history/$v5_archive" | cmp -s - "$v5"; then
            gzip -n -9 -c "$v5" > "$scratch/v5.sqlite.gz"
            mv "$scratch/v5.sqlite.gz" "$history/$v5_archive"
            paths+=("$v5_archive")
          fi
        else
          echo "::warning::v5 grades were not published. Keeping the last valid archive."
        fi
      fi
      python -m scripts.export_prop_scorecard --root "$history" --date "$day"
      paths+=(reports/scorecard.md)
    elif [ "${#paths[@]}" -gt 0 ]; then
      python - "$history" "$day" <<'PY'
from datetime import date, datetime, timezone
from pathlib import Path
import sys

from scripts.export_daily_reports import _nba_report

root, day = Path(sys.argv[1]), date.fromisoformat(sys.argv[2])
report = root / "reports" / "today_nba.md"
report.parent.mkdir(parents=True, exist_ok=True)
report.write_text(_nba_report(root, day, datetime.now(timezone.utc)), encoding="utf-8")
PY
      paths+=(reports/today_nba.md)
    fi

    if [ "${#paths[@]}" -eq 0 ]; then
      exit 0
    fi
    git -C "$history" add -f -- "${paths[@]}"
    if git -C "$history" diff --cached --quiet -- "${paths[@]}"; then
      exit 0
    fi
    git -C "$history" commit --only -m "Refresh NBA v4 and prop reports ($mode / ${GITHUB_RUN_ID:-manual})" -- "${paths[@]}"
    if git -C "$history" push origin HEAD:historical-data; then
      exit 0
    fi
  fi
  if [ "$attempt" -lt 4 ]; then
    sleep "$((attempt * 2))"
  fi
done
echo "::error::Could not publish the isolated v4 shadow and report after four attempts."
exit 1
