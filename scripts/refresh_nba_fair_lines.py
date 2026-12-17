"""Append NBA fair-line revisions using the latest verified pre-tip availability."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
from pathlib import Path
from collections import defaultdict
from contextlib import closing
import sqlite3

from betting_model.game_features import build_matchup_features
from betting_model.game_outcomes import project_game
from betting_model.game_outcomes_archive import archive_forecast
from scripts.generate_game_outcomes import calibrator, history, matchup, schedule
from scripts.run_opportunity_rate_v3_pregame_shadow import EASTERN, _aware_time
from scripts.export_daily_reports import _select_lineup_rows


def _prior_games(games, day, cutoff):
    for game in games:
        start = _aware_time(game.get("date_utc") or game.get("date"))
        retrieved = _aware_time(game.get("retrieved_at"))
        if (start and start.astimezone(EASTERN).date() < day
                and retrieved and start < retrieved <= cutoff
                and str(game.get("status", "")).lower().startswith(("final", "complete"))):
            yield game


def _out_penalty(games, team, athlete_ids):
    """Estimate unreplaced scoring at 12% of recent production, capped at 5 points.

    Averages use the team's last five observed games, including no-appearance
    games, so a long-term absence already reflected in recent form is not
    counted again. This is an explicitly conservative, uncalibrated overlay.
    """
    if not athlete_ids:
        return 0.0
    recent = sorted((g for g in games if team in (g.get("scores") or {})),
                    key=lambda g: _aware_time(g["date_utc"] if "date_utc" in g else g["date"]))[-5:]
    if len(recent) < 3:
        return 0.0
    points = 0.0
    for game in recent:
        used = set()
        for player in game.get("players", []):
            identifier = str(player.get("athlete_id"))
            if player.get("team") != team or identifier not in athlete_ids or identifier in used:
                continue
            try:
                value = float((player.get("stats") or {}).get("points"))
            except (TypeError, ValueError):
                continue
            if 0 <= value <= 100:
                points += value
                used.add(identifier)
    return min(5.0, round(0.12 * points / len(recent), 3))


def refresh(data_root, archive, lineups, day, *, clock=lambda: datetime.now(timezone.utc),
            schedule_reader=schedule):
    cutoff = clock()
    if not lineups.is_file():
        return 0
    with closing(sqlite3.connect(lineups.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM snapshots WHERE slate_date_et = ?", (day.isoformat(),),
        )]
    captures = defaultdict(list)
    for (event_id, _), row in _select_lineup_rows(rows, day, as_of=cutoff).items():
        captures[event_id].append(row)
    if not captures:
        return 0
    games = list(_prior_games(history(data_root, "nba"), day, cutoff))
    if not games:
        return 0
    fit = {}
    count = 0
    for event in schedule_reader("nba", day, 1):
        match = matchup(event)
        if not match:
            continue
        start = _aware_time(match["scheduled_start_utc"])
        tip_status = event.get("status", {}).get("type", {})
        if (start is None or start.astimezone(EASTERN).date() != day or cutoff >= start
                or tip_status.get("state") != "pre"
                or tip_status.get("name", "STATUS_SCHEDULED") not in
                {"STATUS_SCHEDULED", "STATUS_PRE_GAME", "STATUS_DELAYED"}):
            continue
        entries = captures.get(match["event_id"], [])
        home, away = match["home_team"], match["away_team"]
        if ({row["team_abbr"] for row in entries} != {home, away}
                or any(_aware_time(row["tipoff_utc"]) != start for row in entries)):
            continue
        outs = {team: {str(row["espn_athlete_id"]) for row in entries
                       if row["team_abbr"] == team and row["injury_status"] == "OUT"}
                for team in (home, away)}
        if start.date() not in fit:
            fit[start.date()] = calibrator(games, "nba", start)
        features = build_matchup_features(games, "nba", **match)
        for side, team in (("home", home), ("away", away)):
            features[f"{side}_out_offense_penalty"] = _out_penalty(games, team, outs[team])
        forecast_at = clock()
        if forecast_at >= start:
            continue
        row = {
            **project_game(features, calibrator=fit[start.date()]),
            "forecast_timestamp": forecast_at.isoformat(),
            "input_cutoff_timestamp": cutoff.isoformat(),
            "source": "ESPN pregame availability + prior observed NBA results",
            "lineup_captured_at": max((row["captured_at_utc"] for row in entries), key=_aware_time),
            "out_player_ids": {team: sorted(ids) for team, ids in outs.items()},
            "out_offense_penalty": {
                team: features[f"{side}_out_offense_penalty"]
                for side, team in (("home", home), ("away", away))
            },
            "warnings": ["Conservative OUT scoring adjustment; not calibrated on injury effects."],
        }
        saved = archive_forecast(row, archive)
        if saved["ok"]:
            count += 1
    return count


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--lineups", type=Path, required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    args = parser.parse_args(argv)
    count = refresh(args.data_root, args.archive, args.lineups, args.date)
    print(f"NBA fair lines: {count} pre-tip revisions archived for {args.date} ET.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
