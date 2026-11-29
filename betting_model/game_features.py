"""Point-in-time team features from the archived ESPN game log.

Only games strictly earlier than the target event are visible to its features.
"""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import date, datetime
from typing import Any, Iterable


LEAGUE_BASELINES = {"nba": 113.0, "nfl": 22.0}
HOME_ADVANTAGE_DEFAULTS = {"nba": 2.5, "nfl": 1.5}
RECENT_WINDOW = 10
SHRINKAGE_GAMES = 8.0


def _game_date(game: dict[str, Any]) -> date | None:
    raw = game.get("date_utc") or game.get("date") or game.get("start")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None


def _scores(game: dict[str, Any]) -> tuple[str, str, float, float] | None:
    scores = game.get("scores")
    home = game.get("home")
    if not isinstance(scores, dict) or not home or len(scores) < 2:
        return None
    home = str(home)
    if home not in scores:
        return None
    away_teams = [str(team) for team in scores if str(team) != home]
    if len(away_teams) != 1:
        return None
    try:
        hs, aws = float(scores[home]), float(scores[away_teams[0]])
    except (TypeError, ValueError):
        return None
    return home, away_teams[0], hs, aws


def normalize_games(payload: Any) -> list[dict[str, Any]]:
    """Accept the repository's {'games': {event_id: record}} archive shape."""
    games = payload.get("games") if isinstance(payload, dict) else payload
    if isinstance(games, dict):
        rows = []
        for event_id, value in games.items():
            if isinstance(value, dict):
                row = dict(value)
                row.setdefault("id", str(event_id))
                rows.append(row)
        return rows
    if isinstance(games, list):
        return [dict(row) for row in games if isinstance(row, dict)]
    raise ValueError("historical games must be a {'games': {...}} object or list")


def _shrink(value: float, count: int, baseline: float) -> float:
    return (value * count + baseline * SHRINKAGE_GAMES) / (count + SHRINKAGE_GAMES)


def build_game_features(games: Iterable[dict[str, Any]], sport: str) -> list[dict[str, Any]]:
    """Return one feature row per valid game; each row uses prior games only."""
    sport = sport.lower()
    if sport not in LEAGUE_BASELINES:
        raise ValueError("sport must be nba or nfl")
    ordered = []
    for game in games:
        parsed = _scores(game)
        day = _game_date(game)
        if parsed is None or day is None:
            continue
        home, away, hs, aws = parsed
        ordered.append((day, str(game.get("id") or game.get("event_id") or ""), game, home, away, hs, aws))
    ordered.sort(key=lambda item: (item[0], item[1]))

    history: dict[str, list[dict[str, Any]]] = defaultdict(list)
    last_played: dict[str, date] = {}
    league_home_margins: list[float] = []
    output = []
    league_avg = LEAGUE_BASELINES[sport]

    def team_rating(team: str) -> dict[str, float]:
        rows = history[team]
        if not rows:
            return {"offense": league_avg, "defense": league_avg, "net": 0.0,
                    "recent_offense": league_avg, "recent_defense": league_avg,
                    "recent_net": 0.0, "opponent_net": 0.0}
        scored = [r["for"] for r in rows]
        allowed = [r["against"] for r in rows]
        net = [r["for"] - r["against"] for r in rows]
        recent = rows[-RECENT_WINDOW:]
        n = len(rows)
        offense = _shrink(sum(scored) / n, n, league_avg)
        defense = _shrink(sum(allowed) / n, n, league_avg)
        recent_off = _shrink(sum(r["for"] for r in recent) / len(recent), len(recent), league_avg)
        recent_def = _shrink(sum(r["against"] for r in recent) / len(recent), len(recent), league_avg)
        recent_net = recent_off - recent_def
        opp_nets = [r["opponent_net_before"] for r in rows]
        opponent_net = sum(opp_nets) / len(opp_nets) if opp_nets else 0.0
        return {"offense": offense, "defense": defense, "net": offense - defense,
                "recent_offense": recent_off, "recent_defense": recent_def,
                "recent_net": recent_net, "opponent_net": opponent_net}

    for day, event_id, raw, home, away, hs, aws in ordered:
        home_rating = team_rating(home)
        away_rating = team_rating(away)
        home_rest = (day - last_played[home]).days if home in last_played else None
        away_rest = (day - last_played[away]).days if away in last_played else None
        home_adv = (sum(league_home_margins) / len(league_home_margins)
                    if league_home_margins else HOME_ADVANTAGE_DEFAULTS[sport])
        output.append({
            "sport": sport, "event_id": event_id, "date": day.isoformat(),
            "home_team": home, "away_team": away,
            "home": home_rating, "away": away_rating,
            "home_rest_days": home_rest, "away_rest_days": away_rest,
            "home_back_to_back": bool(sport == "nba" and home_rest is not None and home_rest <= 1),
            "away_back_to_back": bool(sport == "nba" and away_rest is not None and away_rest <= 1),
            "home_advantage": home_adv,
            "prior_games": len(league_home_margins),
            "actual_home_score": hs, "actual_away_score": aws,
            "actual_margin": hs - aws, "actual_total": hs + aws,
            "source": raw.get("source") or "historical-data games.json",
        })
        # Update state only after the target row has been emitted.
        home_history = history[home]
        away_history = history[away]
        home_history.append({"for": hs, "against": aws,
                             "opponent_net_before": away_rating["net"]})
        away_history.append({"for": aws, "against": hs,
                             "opponent_net_before": home_rating["net"]})
        last_played[home] = day
        last_played[away] = day
        league_home_margins.append(hs - aws)
    return output
