"""Point-in-time team features from the archived ESPN game log.

All games on a calendar date are treated as simultaneous: features for every
game that date are built from strictly earlier dates, then that date is added
to team histories. Season performance resets by ESPN season_year when present.
"""
from __future__ import annotations

from collections import defaultdict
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


def _season_key(game: dict[str, Any], day: date, sport: str) -> str:
    explicit = game.get("season_year")
    if explicit not in (None, ""):
        return str(explicit)
    # NBA seasons cross calendar years; NFL seasons are calendar-year based.
    year = day.year + 1 if sport == "nba" and day.month >= 7 else day.year
    return str(year)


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
    """Return chronological features with no same-day or future-game leakage."""
    sport = sport.lower()
    if sport not in LEAGUE_BASELINES:
        raise ValueError("sport must be nba or nfl")
    ordered = []
    for game in games:
        parsed, day = _scores(game), _game_date(game)
        if parsed is None or day is None:
            continue
        home, away, hs, aws = parsed
        ordered.append((day, str(game.get("id") or game.get("event_id") or ""),
                        game, home, away, hs, aws, _season_key(game, day, sport)))
    ordered.sort(key=lambda item: (item[0], item[1]))

    # Season-scoped history powers team form. Rest is tracked across seasons.
    history: dict[tuple[str, str], list[dict[str, float]]] = defaultdict(list)
    last_played: dict[str, date] = {}
    league_home_margins: list[float] = []
    output: list[dict[str, Any]] = []
    league_avg = LEAGUE_BASELINES[sport]

    def team_rating(team: str, season: str) -> dict[str, float]:
        rows = history[(season, team)]
        if not rows:
            return {"offense": league_avg, "defense": league_avg, "net": 0.0,
                    "recent_offense": league_avg, "recent_defense": league_avg,
                    "recent_net": 0.0, "opponent_net": 0.0,
                    "season_games": 0, "recent_games": 0}
        scored = [r["for"] for r in rows]
        allowed = [r["against"] for r in rows]
        recent = rows[-RECENT_WINDOW:]
        n = len(rows)
        offense = _shrink(sum(scored) / n, n, league_avg)
        defense = _shrink(sum(allowed) / n, n, league_avg)
        recent_off = _shrink(sum(r["for"] for r in recent) / len(recent), len(recent), league_avg)
        recent_def = _shrink(sum(r["against"] for r in recent) / len(recent), len(recent), league_avg)
        return {
            "offense": offense, "defense": defense, "net": offense - defense,
            "recent_offense": recent_off, "recent_defense": recent_def,
            "recent_net": recent_off - recent_def,
            "opponent_net": sum(r["opponent_net_before"] for r in rows) / n,
            "season_games": n, "recent_games": len(recent),
        }

    # Group by date so no completed result from the same day is used to
    # generate another game's pregame features.
    by_day: dict[date, list[tuple]] = defaultdict(list)
    for item in ordered:
        by_day[item[0]].append(item)

    for day in sorted(by_day):
        day_items = by_day[day]
        staged = []
        for _, event_id, raw, home, away, hs, aws, season in day_items:
            home_rating = team_rating(home, season)
            away_rating = team_rating(away, season)
            home_rest = (day - last_played[home]).days if home in last_played else None
            away_rest = (day - last_played[away]).days if away in last_played else None
            home_adv = (sum(league_home_margins) / len(league_home_margins)
                        if league_home_margins else HOME_ADVANTAGE_DEFAULTS[sport])
            row = {
                "sport": sport, "event_id": event_id, "date": day.isoformat(),
                "scheduled_start_utc": raw.get("date_utc") or raw.get("date") or raw.get("start"),
                "season_year": season, "home_team": home, "away_team": away,
                "home": home_rating, "away": away_rating,
                "home_rest_days": home_rest, "away_rest_days": away_rest,
                "home_back_to_back": bool(sport == "nba" and home_rest is not None and home_rest <= 1),
                "away_back_to_back": bool(sport == "nba" and away_rest is not None and away_rest <= 1),
                "home_advantage": home_adv, "prior_games": len(league_home_margins),
                "actual_home_score": hs, "actual_away_score": aws,
                "actual_margin": hs - aws, "actual_total": hs + aws,
                "source": raw.get("source") or "historical-data games.json",
            }
            output.append(row)
            staged.append((season, home, away, hs, aws, home_rating["net"], away_rating["net"]))
        # Update only after every event on this date has received its features.
        for season, home, away, hs, aws, home_net, away_net in staged:
            # Opponent strength faced is the opponent's rating available pregame.
            home_rows = history[(season, home)]
            away_rows = history[(season, away)]
            home_rows.append({"for": hs, "against": aws, "opponent_net_before": away_net})
            away_rows.append({"for": aws, "against": hs, "opponent_net_before": home_net})
            last_played[home] = day
            last_played[away] = day
            league_home_margins.append(hs - aws)
    return output



def build_matchup_features(
    games: Iterable[dict[str, Any]], sport: str, *, home_team: str,
    away_team: str, scheduled_start_utc: str, event_id: str = "upcoming",
    season_year: int | str | None = None,
) -> dict[str, Any]:
    """Build a pregame feature row for a not-yet-played matchup.

    The synthetic score is used only to make the target event recognizable by
    the shared chronological feature builder; it is not part of the returned
    ratings and no archive or input file is modified.
    """
    target = {
        "id": str(event_id), "date_utc": scheduled_start_utc,
        "home": str(home_team),
        "scores": {str(home_team): 0, str(away_team): 0},
        "source": "upcoming matchup",
    }
    if season_year is not None:
        target["season_year"] = season_year
    rows = build_game_features([*games, target], sport)
    matches = [row for row in rows if row["event_id"] == str(event_id)]
    if not matches:
        raise ValueError("unable to build matchup features; check schedule timestamp and teams")
    return matches[-1]
