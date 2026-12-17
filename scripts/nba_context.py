"""Point-in-time NBA schedule and spread context shared by reports and v5."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

if __package__:
    from .game_line_grading import _number, _time, game_line_deltas, matched_market_line
else:
    from game_line_grading import _number, _time, game_line_deltas, matched_market_line

EASTERN = ZoneInfo("America/New_York")
TEAM_ALIASES = {"GSW": "GS", "NOP": "NO", "NYK": "NY", "SAS": "SA",
                "UTA": "UTAH", "WAS": "WSH", "BKN": "BKN", "BRK": "BKN", "PHO": "PHX"}


def team_key(team):
    name = str(team or "").strip().upper()
    return TEAM_ALIASES.get(name, name)


def _teams(game):
    teams = [game.get("home_team") or game.get("home"),
             game.get("away_team") or game.get("away")]
    scores = game.get("scores")
    if isinstance(scores, dict):
        teams.extend(scores)
    return {team_key(team) for team in teams if team}


def _played_on(games, day):
    teams = set()
    for game in games:
        status = str(game.get("status") or "").lower()
        if "postpon" in status or "cancel" in status:
            continue
        stamp = _time(game.get("scheduled_start_utc") or game.get("date_utc")
                      or game.get("event_start") or game.get("date") or game.get("start"))
        if stamp and stamp.astimezone(EASTERN).date() == day:
            teams.update(_teams(game))
    return teams


def back_to_back_teams(games, day):
    """Teams on both ET calendar dates, not teams within a sliding 24-hour window."""
    games = list(games)
    return _played_on(games, day - timedelta(days=1)) & _played_on(games, day)


def is_blowout(market_spread, fair_spread):
    spread = _number(market_spread)
    if spread is None:
        spread = _number(fair_spread)
    return spread is not None and abs(spread) >= 10.5


def read_schedule_history(root, as_of=None):
    try:
        games = json.loads((Path(root) / "data" / "nba" / "games.json").read_text())["games"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    if isinstance(games, dict):
        games = games.values()
    elif not isinstance(games, list):
        return []
    return [
        row for row in games if isinstance(row, dict)
        and (as_of is None or (stamp := _time(row.get("retrieved_at"))) is None or stamp <= as_of)
    ]


def context_from_rows(fair_rows, markets, history, day, as_of=None):
    games = {str(row["event_id"]): row for row in fair_rows if row.get("event_id") is not None}
    for (sport, event), row in markets.items():
        start = _time(row.get("scheduled_start_utc"))
        if sport == "nba" and start and start.astimezone(EASTERN).date() == day:
            games.setdefault(str(event), row)
    b2b = back_to_back_teams([*history, *games.values()], day)
    output = {}
    for event, fair in games.items():
        market = matched_market_line(fair, markets.get(("nba", event)), as_of=as_of) or {}
        spread_delta, _ = game_line_deltas(fair, market)
        output[event] = {
            "b2b_teams": b2b & _teams(fair),
            "blowout": is_blowout(market.get("market_home_spread"), fair.get("fair_home_spread")),
            "check_news": spread_delta is not None and abs(spread_delta) >= 4.0 - 1e-9,
        }
    return output


def game_context(root, day, as_of=None):
    # Reuse the same dated, immutable fair rows as the phone report.
    from .export_daily_reports import _game_rows
    from .collect_espn_game_lines import load_market_lines
    root = Path(root)
    return context_from_rows(
        _game_rows(root, "nba", day, day + timedelta(days=1)), load_market_lines(root),
        read_schedule_history(root, as_of), day, as_of,
    )
