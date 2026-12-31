"""Generate and grade prospective NBA v3 forecasts in a dedicated archive."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime, time, timezone
from pathlib import Path
from time import perf_counter
from zoneinfo import ZoneInfo

from betting_model.forecast_archive import archive_forecast, connect
from betting_model.opportunity_rate_v3 import PREGAME_MODEL_VERSION, project_opportunity_rate_v3

from scripts.backtest_opportunity_rate_v3 import _WalkForwardIndex
from scripts.generate_pregame_forecasts import (
    MARKET_SELECTIONS, _aware_time, _load_games, _utc_now, team_roster,
    upcoming_events,
)
from scripts.grade_forecast_archive import grade

MODEL_VERSION = "opportunity-rate-v3"
MARKETS = MARKET_SELECTIONS["nba"]
EASTERN = ZoneInfo("America/New_York")


def _observed_games(games, as_of):
    observed = []
    for event_id, game in games.items():
        if not isinstance(game, dict) or game.get("season_type_id") != 2:
            continue
        start = _aware_time(game.get("date_utc"))
        retrieved = _aware_time(game.get("retrieved_at"))
        status = str(game.get("status") or "").casefold()
        if (start is not None and retrieved is not None and start < retrieved <= as_of
                and status.startswith(("final", "complete"))):
            observed.append((start, event_id, game))
    return observed


def _migrate_shadow_unique_index(conn):
    """Install the shared index inside the caller's write transaction."""
    # Morning uses one key per date. Evening uses one per lineup capture.
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS v3_shadow_revision_key
        ON forecast_snapshots (
            model_version, date(event_start), event_id, player_id, market,
            COALESCE(CASE WHEN model_version = 'opportunity-rate-v3-pregame'
                THEN json_extract(payload_json, '$.lineup_captured_at') END, '')
        )
    """)
    conn.execute("DROP INDEX IF EXISTS v3_shadow_daily_key")
    conn.execute("DROP INDEX IF EXISTS v3_shadow_morning_key")


def _save_snapshots(archive, snapshots):
    if archive.exists():
        # Check ownership before the shared archive helper opens it for writing.
        with closing(sqlite3.connect(archive.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            if conn.execute("""
                SELECT 1 FROM forecast_snapshots
                WHERE model_version NOT IN (?, ?) OR sport != 'nba' LIMIT 1
            """, (MODEL_VERSION, PREGAME_MODEL_VERSION)).fetchone():
                raise ValueError("expected a dedicated NBA opportunity-rate-v3 archive")

    counts = Counter()
    with closing(connect(archive)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            _migrate_shadow_unique_index(conn)
        for snapshot in snapshots:
            with conn:
                # Serialize the existence check and append across local writers.
                conn.execute("BEGIN IMMEDIATE")
                event_start = snapshot["event_start"]
                if conn.execute("""
                    SELECT 1 FROM forecast_snapshots
                    WHERE date(event_start) = date(?) AND event_id = ?
                      AND player_id = ? AND market = ? AND model_version = ?
                """, (event_start, snapshot["event_id"], snapshot["player_id"],
                      snapshot["market"], MODEL_VERSION)).fetchone():
                    counts["duplicates"] += 1
                    continue
                saved = archive_forecast(snapshot, archive, _connection=conn)
                if saved["ok"]:
                    counts["archived"] += 1
                elif saved["reason"] == "event has started or finished":
                    counts["started"] += 1
                else:
                    raise ValueError(f"shadow snapshot rejected: {saved['reason']}")
    return counts


def generate(data_root: Path, archive: Path, *, days: int = 1):
    if not 1 <= days <= 14:
        raise ValueError("days must be between 1 and 14")
    games, updated = _load_games("nba", data_root)
    as_of = _utc_now()
    if updated and _aware_time(updated) > as_of:
        raise ValueError("historical data update is after the forecast input cutoff")
    observed = _observed_games(games, as_of)
    events, errors = upcoming_events("nba", start_day=as_of.astimezone(EASTERN).date(), days=days)
    rosters = {}
    indexes = {}
    snapshots = []
    for event in events:
        start = _aware_time(event["event_start"])
        if start is None or start <= as_of:
            continue
        # Respect the engine's UTC game date and exclude earlier games on the
        # same Eastern slate, including games tipping after UTC midnight.
        utc_day = datetime.combine(start.date(), time.min, timezone.utc)
        eastern_day = datetime.combine(start.astimezone(EASTERN).date(), time.min, EASTERN)
        cutoff = min(utc_day, eastern_day, as_of)
        if cutoff not in indexes:
            indexes[cutoff] = _WalkForwardIndex({
                event_id: game for when, event_id, game in observed if when < cutoff
            })
        index = indexes[cutoff]
        event_start = start.isoformat()
        index.advance(event_start)
        teams = (
            (event["home_team_id"], event["home_team"], event["away_team"]),
            (event["away_team_id"], event["away_team"], event["home_team"]),
        )
        for team_id, team, opponent in teams:
            if team_id not in rosters:
                try:
                    rosters[team_id] = team_roster("nba", team_id)
                except (RuntimeError, ValueError) as exc:
                    rosters[team_id] = []
                    errors.append(f"NBA roster {team_id}: {exc}")

            for player in rosters[team_id]:
                player_id = player["player_id"]
                for market, (_, opp_window, eff_window, shrinkage) in MARKETS.items():
                    history = index.player_history(player_id, market)
                    if len(history) < 3:
                        continue
                    result = project_opportunity_rate_v3(
                        market, history[-eff_window:], history[-opp_window:],
                        games={}, player_id=player_id, before_event_time=event_start,
                        pooled_prior_efficiency=index.league_prior(market),
                        shrinkage_strength=shrinkage,
                        role_context=index.role_context(player_id, market, event_start)
                        if market != "3PM" else None,
                    )
                    if not result["ok"]:
                        continue
                    projection_time = _utc_now()
                    if projection_time >= start:
                        continue
                    snapshots.append({
                        **result,
                        "sport": "nba",
                        "event_id": event["event_id"],
                        "event_start": event_start,
                        "player_id": player_id,
                        "player_name": player["player_name"],
                        "team": team,
                        "opponent": opponent,
                        "market": market,
                        "model_version": MODEL_VERSION,
                        "projection_at": projection_time.isoformat(),
                        "projection_input_at": updated,
                        "projection_input_source": "NBA games.json updated" if updated else None,
                        "source": "ESPN schedule, rosters and prior final NBA box scores",
                        "history_before": cutoff.isoformat(),
                    })
    counts = _save_snapshots(archive, snapshots)
    return {
        "events": len(events), "archived": counts["archived"],
        "duplicates": counts["duplicates"], "started": counts["started"],
        "errors": errors,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--days", type=int, default=1)
    args = parser.parse_args()
    started = perf_counter()
    generation = generate(args.data_root, args.archive, days=args.days)
    print(f"NBA morning v3 forecast generation: {perf_counter() - started:.2f}s", file=sys.stderr, flush=True)
    started = perf_counter()
    grading = grade(args.archive, args.data_root)
    print(f"NBA morning v3 archive grading: {perf_counter() - started:.2f}s", file=sys.stderr, flush=True)
    print(json.dumps({
        "generation": generation,
        "grading": {key: grading[key] for key in (
            "graded", "void_dnp", "unresolved", "result_rejected", "errors",
        )},
    }, indent=2))


if __name__ == "__main__":
    main()
