"""Revise NBA v3 shadow forecasts with the latest ESPN pre-tip lineup capture."""
from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from time import perf_counter, sleep

from betting_model.forecast_archive import archive_forecast, connect
from betting_model.opportunity_rate_v3 import (
    PREGAME_MODEL_VERSION, build_role_minutes_baselines, is_prior_game_date,
    project_opportunity_rate_v3,
)
from scripts.backtest_opportunity_rate_v3 import _WalkForwardIndex
from scripts.collect_nba_pregame_lineups import ESPN, FETCH_ERRORS, fetch_json, is_pregame, slate_date
from scripts.generate_pregame_forecasts import _season_type_id
from scripts.grade_forecast_archive import grade
from scripts.run_opportunity_rate_v3_shadow import (
    EASTERN, MARKETS, MODEL_VERSION, _aware_time, _load_games, _migrate_shadow_unique_index,
    _observed_games, _utc_now,
)


class TipoffPassed(Exception):
    """Abort the whole event revision if tip-off passes while saving."""


def latest_lineups(path, day, as_of):
    if not path.is_file():
        return {}
    lineups = defaultdict(list)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            WITH eligible AS (
                SELECT *, MAX(captured_at_utc) OVER (PARTITION BY espn_event_id) AS latest
                FROM snapshots
                WHERE slate_date_et = ? AND is_pregame = 1 AND source IN ('ESPN', 'ESPN+NBA CDN')
                  AND julianday(captured_at_utc) < julianday(tipoff_utc)
                  AND julianday(captured_at_utc) <= julianday(?)
            )
            SELECT * FROM eligible WHERE captured_at_utc = latest
            ORDER BY espn_event_id, team_abbr, espn_athlete_id
        """, (day.isoformat(), as_of.isoformat()))
        for row in rows:
            lineups[row["espn_event_id"]].append(dict(row))
    return lineups


def _scheduled_events(day):
    for attempt in range(3):
        try:
            scoreboard = fetch_json(f"{ESPN}/scoreboard?dates={day:%Y%m%d}")
            events = scoreboard["events"]
            if not isinstance(events, list):
                raise ValueError("ESPN scoreboard has no usable event array")
            break
        except FETCH_ERRORS + (KeyError,) as error:
            if attempt == 2:
                raise RuntimeError("Could not revalidate pre-tip ESPN schedule") from error
            sleep(attempt + 1)
    for event in events:
        if _season_type_id(event) != 2 or not event.get("competitions"):
            continue
        competition = event["competitions"][0]
        start = _aware_time(competition.get("date") or event.get("date"))
        status = event.get("status", competition.get("status", {})).get("type", {})
        if (start is not None and start.astimezone(EASTERN).date() == day
                and is_pregame(status, start, _utc_now())):
            teams = {entry["team"]["abbreviation"] for entry in competition["competitors"]}
            if len(teams) == 2:
                yield str(event["id"]), start, teams


def _captured_schedule(path, capture_id, day, as_of, lineups):
    """Use only the same workflow attempt's recent, validated pre-tip events."""
    if not capture_id:
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute("""
            SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pregame_capture_schedule'
        """).fetchone():
            return []
        rows = conn.execute("""
            SELECT event_id, captured_at, tipoff_at, home_team, away_team
            FROM pregame_capture_schedule WHERE capture_id = ? AND slate_date = ?
        """, (capture_id, day.isoformat())).fetchall()
    events = []
    for event, captured, start, home, away in rows:
        entries = lineups.get(event, [])
        capture_time, tipoff = _aware_time(captured), _aware_time(start)
        if (not entries or home == away or capture_time is None or tipoff is None
                or not as_of - timedelta(minutes=15) <= capture_time <= as_of < tipoff
                or tipoff.astimezone(EASTERN).date() != day
                or any(row["captured_at_utc"] != captured for row in entries)):
            continue
        events.append((event, tipoff, {home, away}))
    return events


def _check_archive(path):
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            if conn.execute("""
                SELECT 1 FROM forecast_snapshots
                WHERE sport != 'nba' OR model_version NOT IN (?, ?) LIMIT 1
            """, (MODEL_VERSION, PREGAME_MODEL_VERSION)).fetchone():
                raise ValueError("expected a dedicated NBA opportunity-rate-v3 archive")


def _save_event(path, event_id, start, captured_at, snapshots, out_count):
    if _utc_now() >= start:
        return None
    with closing(connect(path)) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            _migrate_shadow_unique_index(conn)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS v3_pregame_revisions (
                    event_id TEXT NOT NULL,
                    lineup_captured_at TEXT NOT NULL,
                    out_count INTEGER NOT NULL,
                    PRIMARY KEY (event_id, lineup_captured_at)
                )
            """)
            latest = conn.execute("""
                SELECT MAX(lineup_captured_at) FROM v3_pregame_revisions WHERE event_id = ?
            """, (event_id,)).fetchone()[0]
            if latest is not None and latest >= captured_at:
                return None
            for snapshot in snapshots:
                saved = archive_forecast(snapshot, path, _connection=conn)
                if saved.get("reason") == "event has started or finished":
                    raise TipoffPassed
                if not saved["ok"]:
                    raise ValueError(f"pregame snapshot rejected: {saved['reason']}")
            if _utc_now() >= start:
                raise TipoffPassed
            conn.execute("INSERT INTO v3_pregame_revisions VALUES (?, ?, ?)",
                         (event_id, captured_at, out_count))
    return len(snapshots)


def generate(data_root, archive, lineup_archive, day, *, capture_id=None):
    _check_archive(archive)
    as_of = _utc_now()
    lineups = latest_lineups(lineup_archive, day, as_of)
    if not lineups:
        return []
    try:
        scheduled_events = list(_scheduled_events(day))
    except RuntimeError:
        scheduled_events = _captured_schedule(lineup_archive, capture_id, day, _utc_now(), lineups)
        if not scheduled_events:
            raise
        print("ESPN schedule recheck unavailable; using validated same-sweep pre-tip schedules.")
    games, updated = _load_games("nba", data_root)
    if updated and _aware_time(updated) > as_of:
        raise ValueError("historical data update is after the forecast input cutoff")
    observed = _observed_games(games, as_of)
    indexes = {}
    output = []
    for event_id, start, teams in scheduled_events:
        entries = lineups.get(event_id, [])
        if not entries or not {row["team_abbr"] for row in entries} <= teams:
            continue
        if any(_aware_time(row["tipoff_utc"]) != start for row in entries):
            continue
        captured_at = entries[0]["captured_at_utc"]
        if _aware_time(captured_at) >= start:
            continue
        event_start = start.isoformat()
        date_key = start.date()
        if date_key not in indexes:
            history_games = {
                gid: game for when, gid, game in observed if is_prior_game_date(when, start)
            }
            index = _WalkForwardIndex(history_games)
            index.advance(event_start)
            indexes[date_key] = index, build_role_minutes_baselines(history_games, event_start)
        index, baselines = indexes[date_key]
        snapshots, exclusions, flips = [], [], []
        for player in entries:
            pid, name, team = (player[key] for key in ("espn_athlete_id", "player_name", "team_abbr"))
            role, injury = player["expected_role"], player["injury_status"]
            if role == "out" or injury == "OUT":
                exclusions.append(name)
                continue
            # Injury/roster data can be current without a verified role or
            # active status. Keep the historical role instead of forcing bench.
            role = role if role in {"starter", "bench"} else None
            injury = injury if injury != "UNKNOWN" else None
            player_flip = None
            for market, (_, opp_window, eff_window, shrinkage) in MARKETS.items():
                history = index.player_history(pid, market)
                if len(history) < 3:
                    continue
                confidence = player["role_confidence"]
                # NBA's official pre-tip flag is equivalent to an ESPN
                # confirmation for the existing v3 role confidence weights.
                if confidence == "confirmed_nba_cdn":
                    confidence = "confirmed_pregame"
                result = project_opportunity_rate_v3(
                    market, history[-eff_window:], history[-opp_window:],
                    games={}, player_id=pid, before_event_time=event_start,
                    pooled_prior_efficiency=index.league_prior(market), shrinkage_strength=shrinkage,
                    role_context=index.role_context(pid, market, event_start, expected_role=role)
                    if market != "3PM" else None,
                    pregame_expected_role=role, pregame_injury_status=injury,
                    role_confidence=confidence, role_minutes_baselines=baselines,
                )
                if not result["ok"]:
                    continue
                metadata = result["role_metadata"]
                if metadata["is_role_flip"]:
                    player_flip = f"{name} ({metadata['historical_role']} → {role})"
                snapshots.append({
                    **result, "sport": "nba", "event_id": event_id, "event_start": event_start,
                    "player_id": pid, "player_name": name, "team": team,
                    "opponent": next(iter(teams - {team})), "market": market,
                    "model_version": PREGAME_MODEL_VERSION, "projection_at": _utc_now().isoformat(),
                    "projection_input_at": max(filter(None, (updated, captured_at)), key=_aware_time),
                    "projection_input_source": f"NBA games.json and {player['source']} lineup capture",
                    "lineup_captured_at": captured_at,
                    "source": f"{player['source']} pregame availability and prior final NBA box scores",
                })
            if player_flip:
                flips.append(player_flip)
        if not snapshots:
            continue
        try:
            count = _save_event(archive, event_id, start, captured_at, snapshots, len(exclusions))
        except TipoffPassed:
            continue
        if count is not None:
            output.append((" / ".join(sorted(teams)), count, flips, exclusions))
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--lineups", type=Path, required=True)
    parser.add_argument("--date")
    parser.add_argument("--capture-id")
    args = parser.parse_args()
    day = slate_date(_utc_now(), args.date)
    started = perf_counter()
    revisions = generate(args.data_root, args.archive, args.lineups, day, capture_id=args.capture_id)
    print(f"NBA v3 pregame forecast generation: {perf_counter() - started:.2f}s", file=sys.stderr, flush=True)
    print(f"### NBA v3 pregame shadow · {day} ET\n")
    if revisions:
        print("| Game | Forecasts | Role flips (spot starters / demotions) | OUT exclusions |")
        print("|---|---:|---|---|")
        for matchup, count, flips, exclusions in revisions:
            print(f"| {matchup} | {count} | {', '.join(flips) or '—'} | {', '.join(exclusions) or '—'} |")
    else:
        print("No new eligible pre-tip v3 forecasts; existing snapshots are unchanged.")
    if args.archive.exists():
        started = perf_counter()
        graded = grade(args.archive, args.data_root)
        print(f"NBA v3 pregame archive grading: {perf_counter() - started:.2f}s", file=sys.stderr, flush=True)
        print(f"\nNew grades across shadow versions: {graded['graded']} final, {graded['void_dnp']} DNP.")


if __name__ == "__main__":
    main()
