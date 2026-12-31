#!/usr/bin/env bash
# Publish exact-parent NBA pregame revisions and the mobile report together.
# A concurrent historical-data writer forces a new build from the winning tip.
set -euo pipefail

history="${1:?expected historical-data checkout}"
slate_date="${2:-$(TZ=America/New_York date +%F)}"
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT
v3_path=forecasts/opportunity_rate_v3_shadow.sqlite.gz
v4_path=forecasts/opportunity_rate_v4_shadow.sqlite.gz
fair_path=forecasts/game_outcomes.sqlite.gz
v5_path=forecasts/opportunity_rate_v5_shadow.sqlite.gz
lineup_path=forecasts/nba_pregame_lineups.sqlite.gz
report_path=reports/today_nba.md
v3="$scratch/v3.sqlite"
v4="$scratch/v4.sqlite"
lineups="$scratch/lineups.sqlite"
fair="$scratch/fair.sqlite"
v5="$scratch/v5.sqlite"
summary="$scratch/v3-summary.md"
paired_summary="$scratch/paired-summary.md"
cached_inputs=""
capture_id="${GITHUB_RUN_ID:-local}/${GITHUB_RUN_ATTEMPT:-1}"

# shellcheck disable=SC1091
source scripts/report_market_inputs.sh
capture_report_markets "$scratch/markets" "$slate_date" nba
capture_report_props "$scratch/markets" "$slate_date" nba
git -C "$history" config user.name "github-actions[bot]"
git -C "$history" config user.email "41898282+github-actions[bot]@users.noreply.github.com"

restore_archive() {
  local stored="$1" database="$2"
  rm -f "$database" "$database-wal" "$database-shm"
  if [ -s "$history/$stored" ]; then
    gzip -dc "$history/$stored" > "$database"
  fi
}

save_archive() {
  local stored="$1" database="$2"
  if [ -s "$database" ] && { [ ! -s "$history/$stored" ] || ! gzip -dc "$history/$stored" | cmp -s - "$database"; }; then
    mkdir -p "$history/forecasts"
    gzip -n -9 -c "$database" > "$history/$stored"
    changed_paths+=("$stored")
  fi
}

stage() {
  printf '[%s] NBA pregame attempt %s · %s (%ss elapsed)\n' \
    "$(date -u +%FT%TZ)" "$attempt" "$*" "$SECONDS"
}

for attempt in 1 2 3 4; do
  stage "fetch historical-data"
  if git -C "$history" fetch origin historical-data; then
    git -C "$history" reset --hard FETCH_HEAD
    changed_paths=()
    v4_ready=false
    report_args=(--root "$history" --date "$slate_date" --league nba)
    restore_archive "$lineup_path" "$lineups"

    # A rejected push caused by an independent ESPN odds/report commit
    # does not change the exact v3/v4 model inputs. Re-use the locally
    # generated pre-tip pair ONLY when all relevant git blobs are identical.
    # Changed lineups, history, parent archive, or graded child archive force
    # an entirely new calculation from the winning branch.
    input_key="$(git -C "$history" ls-tree HEAD -- data/nba/games.json "$lineup_path" "$v3_path" "$v4_path")"
    if [ -n "$cached_inputs" ] && [ "$cached_inputs" = "$input_key" ] &&
        [ -s "$v3" ] && [ -s "$v4" ]; then
      stage "reuse exact v3/v4 pair; model input blobs unchanged"
      save_archive "$v3_path" "$v3"
      save_archive "$v4_path" "$v4"
      v4_ready=true
    else
      if [ -n "$cached_inputs" ]; then
        # A genuine daily-data or archive change must rebuild against the
        # winning tip; never overwrite newly written grades or pair a stale
        # v4 child with a different v3 parent.
        stage "model inputs changed; rebuild from current historical-data"
      fi
      cached_inputs=""
      stage "restore v3/v4 archives"
      restore_archive "$v3_path" "$v3"
      v4_readable=true
      if ! restore_archive "$v4_path" "$v4"; then
        v4_readable=false
      fi
      stage "generate v3 (bounded)"
      if timeout 720s python -m scripts.run_opportunity_rate_v3_pregame_shadow \
          --archive "$v3" --lineups "$lineups" --data-root "$history/data" \
          --capture-id "$capture_id" --date "$slate_date" > "$paired_summary"; then
        save_archive "$v3_path" "$v3"
        stage "v3 complete"
        if [ -s "$v3" ] && [ -s "$lineups" ]; then
          stage "generate v4 (bounded)"
          if [ "$v4_readable" = true ] && timeout 180s python -m scripts.run_opportunity_rate_v4_shadow \
              --archive "$v4" --lineups "$lineups" --data-root "$history/data" \
              --v3-archive "$v3" --date "$slate_date" --skip-grade >> "$paired_summary"; then
            save_archive "$v4_path" "$v4"
            v4_ready=true
            cached_inputs="$input_key"
            stage "v4 complete"
          else
            report_args+=(--v4-refresh-failed)
            echo "::warning::NBA v4 failed; keeping the saved v4 archive and publishing valid v3 inputs."
            printf '\nNBA v4 failed; the report shows saved v4 matches only.\n' >> "$paired_summary"
          fi
        fi
      else
        report_args+=(--v4-refresh-failed)
        echo "::warning::NBA v3 pregame failed; not generating v4 from an unverified parent."
      fi
    fi
    cp "$paired_summary" "$summary"

    stage "merge fresh market snapshots"
    merge_report_markets "$history" "$scratch/markets"
    merge_report_props "$history" "$scratch/markets"
    if [ -s "$history/$PROPLINE_ARCHIVE" ]; then
      changed_paths+=("$PROPLINE_ARCHIVE")
    fi
    if [ -s "$history/$MARKET_ARCHIVE" ]; then
      changed_paths+=("$MARKET_ARCHIVE")
    fi
    if [ -s "$lineups" ]; then
      stage "refresh fair lines (bounded)"
      if restore_archive "$fair_path" "$fair" && timeout 300s python -m scripts.refresh_nba_fair_lines \
          --archive "$fair" --lineups "$lineups" --data-root "$history/data" \
          --date "$slate_date" >> "$summary"; then
        save_archive "$fair_path" "$fair"
      else
        echo "::warning::NBA fair-line refresh failed; keeping saved game lines."
      fi
    fi
    if [ "$v4_ready" = true ] && [ -s "$v4" ]; then
      stage "generate optional v5 (bounded)"
      if restore_archive "$v5_path" "$v5" && timeout 180s python -m scripts.run_opportunity_rate_v5_shadow \
          --archive "$v5" --v4-archive "$v4" --lineups "$lineups" --data-root "$history/data" \
          --context-root "$history" --date "$slate_date" --skip-grade >> "$summary"; then
        save_archive "$v5_path" "$v5"
      else
        echo "::warning::NBA v5 shadow failed; primary v4 publication continues."
      fi
    fi
    stage "render NBA report"
    if python -m scripts.export_daily_reports "${report_args[@]}"; then
      changed_paths+=("$report_path")
    else
      echo "::warning::NBA mobile export failed; publishing valid archives independently."
    fi

    if [ "${#changed_paths[@]}" -gt 0 ]; then
      git -C "$history" add -f -- "${changed_paths[@]}"
    fi
    if [ "${#changed_paths[@]}" -eq 0 ] || git -C "$history" diff --cached --quiet -- "${changed_paths[@]}"; then
      tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}" < "$summary"
      exit 0
    fi
    git -C "$history" commit --only -m "Refresh paired NBA pregame archives and mobile report (${GITHUB_RUN_ID:-manual})" -- "${changed_paths[@]}"
    stage "push paired archives and report"
    if git -C "$history" push origin HEAD:historical-data; then
      stage "publish complete"
      tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}" < "$summary"
      exit 0
    fi
  fi
  if [ "$attempt" -lt 4 ]; then
    sleep "$((attempt * 2))"
  fi
done
echo "::error::Could not publish NBA pregame archives and mobile report after four attempts."
exit 1
