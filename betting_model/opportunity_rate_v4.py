"""Conservative matchup and returning-co-star factors for NBA v4 shadow only."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from statistics import mean

from .features import _event_time, _minutes, _number, _pair
from .opportunity_rate_v3 import EASTERN, is_prior_game_date

MODEL_VERSION = "opportunity-rate-v4"
MARKETS = ("PTS", "REB", "AST")
ALLOWANCE_WINDOW = 16
MIN_OPPONENT_GAMES = 5
MIN_LEAGUE_TEAMS = 12
RECENT_GAMES = 5
MIN_BASELINE_GAMES = 5
MIN_STAR_MINUTES = 100


def allowance_multiplier(opponent_allowed, league_allowed):
    """Relative allowed statistic, bounded to ±10%; missing/invalid is neutral."""
    opponent, league = _number(opponent_allowed), _number(league_allowed)
    if opponent is None or not league:
        return 1.0
    return min(1.10, max(0.90, opponent / league))


def dampening_factor(recent, baseline):
    """Halfway regress an inflated rate, without increasing or cutting >10%."""
    recent, baseline = _number(recent), _number(baseline)
    if not recent or baseline is None or recent <= baseline:
        return 1.0
    return max(0.90, (recent + baseline) / (2 * recent))


@dataclass(frozen=True)
class PlayerBox:
    minutes: float
    assists: float | None
    usage: float | None


@dataclass(frozen=True)
class TeamGame:
    players: dict[str, PlayerBox]


def _box(row):
    if not isinstance(row, dict) or row.get("dnp") is True or row.get("category"):
        return None
    stats = row.get("stats")
    if not isinstance(stats, dict) or not (minutes := _minutes(stats.get("minutes"))):
        return None
    fga = _pair(stats.get("fieldGoalsMade-fieldGoalsAttempted"), "-", 1)
    fta = _pair(stats.get("freeThrowsMade-freeThrowsAttempted"), "-", 1)
    fga = fga if fga is not None else _number(stats.get("fieldGoalsAttempted"))
    fta = fta if fta is not None else _number(stats.get("freeThrowsAttempted"))
    tov = _number(stats.get("turnovers"))
    # Shooting possessions used, per minute when aggregated. This is a box
    # score proxy, not the official lineup-adjusted usage percentage.
    usage = fga + 0.44 * fta + tov if None not in (fga, fta, tov) else None
    return PlayerBox(minutes, _number(stats.get("assists")), usage)


def _per_minute(boxes, attr):
    valid = [box for box in boxes if getattr(box, attr) is not None]
    minutes = sum(box.minutes for box in valid)
    if not minutes:
        return None, 0, 0
    return sum(getattr(box, attr) for box in valid) / minutes, len(valid), minutes


class PriorContext:
    """The target season's observed finals, strictly before the target slate."""

    def __init__(self, games, start: datetime, as_of: datetime):
        local_start = start.astimezone(EASTERN)
        season = local_start.year + (local_start.month >= 7)
        self.latest_retrieved_at = None
        self.team_games = defaultdict(list)
        self.allowed = defaultdict(lambda: defaultdict(list))
        observed = []
        for gid, game in games.items():
            if not isinstance(game, dict) or str(game.get("season_type_id")) != "2":
                continue
            if str(game.get("season_year")) != str(season):
                continue
            when, retrieved = (_event_time(game.get(key)) for key in ("date_utc", "retrieved_at"))
            if when is None or retrieved is None or not when < retrieved <= as_of:
                continue
            if not is_prior_game_date(when, start):
                continue
            if not str(game.get("status") or "").casefold().startswith(("final", "complete")):
                continue
            observed.append((when, str(gid), retrieved, game))
        for _, _, retrieved, game in sorted(observed):
            scores = game.get("scores")
            if not isinstance(scores, dict) or len(scores) != 2:
                continue
            teams = tuple(scores)
            self.latest_retrieved_at = max(retrieved, self.latest_retrieved_at or retrieved)
            stats_by_team = {
                row.get("team"): row["stats"] for row in (game.get("team_stats") or [])
                if isinstance(row, dict) and isinstance(row.get("stats"), dict)
            }
            boxes_by_team = defaultdict(dict)
            for player in game.get("players") or []:
                if (box := _box(player)) is not None and player.get("athlete_id"):
                    boxes_by_team[player.get("team")][str(player["athlete_id"])] = box
            for team, opponent in (teams, teams[::-1]):
                stats = stats_by_team.get(opponent, {})
                values = {
                    "PTS": _number(scores[opponent]),
                    "REB": _number(stats.get("totalRebounds", stats.get("rebounds"))),
                    "AST": _number(stats.get("assists")),
                }
                for market, stat in values.items():
                    if stat is not None and stat > 0:
                        self.allowed[market][team].append(stat)
                # A partial box is not evidence that another athlete missed.
                if len(boxes_by_team[team]) >= 8:
                    self.team_games[team].append(TeamGame(boxes_by_team[team]))

        self.league_allowed = {}
        for market, clubs in self.allowed.items():
            averages = [mean(results[-ALLOWANCE_WINDOW:]) for results in clubs.values()
                        if len(results) >= MIN_OPPONENT_GAMES]
            if len(averages) >= MIN_LEAGUE_TEAMS:
                self.league_allowed[market] = mean(averages)

    def matchup(self, opponent):
        factors = {}
        for market in MARKETS:
            past = self.allowed.get(market, {}).get(opponent, [])
            average = mean(past[-ALLOWANCE_WINDOW:]) if len(past) >= MIN_OPPONENT_GAMES else None
            factors[market] = allowance_multiplier(average, self.league_allowed.get(market))
        return factors

    def returning_stars(self, team, lineup):
        """At most three candidates: top two qualified usage rates and AST leader."""
        games = self.team_games.get(team, [])
        active = {str(row.get("espn_athlete_id")) for row in lineup if
                  row.get("team_abbr") == team and row.get("injury_status") == "ACTIVE"
                  and row.get("expected_role") != "out"}
        roster = {str(row.get("espn_athlete_id")) for row in lineup if row.get("team_abbr") == team}
        if not games or not active:
            return []
        person_games = defaultdict(list)
        for game in games:
            for pid, box in game.players.items():
                if pid in roster:
                    person_games[pid].append(box)
        usage, assists = [], []
        for pid, boxes in person_games.items():
            rate, n, minutes = _per_minute(boxes, "usage")
            if n >= MIN_BASELINE_GAMES and minutes >= MIN_STAR_MINUTES:
                usage.append((rate, pid))
            ast, n, minutes = _per_minute(boxes, "assists")
            if n >= MIN_BASELINE_GAMES and minutes >= MIN_STAR_MINUTES:
                assists.append((ast * minutes, pid))
        ranked = list(dict.fromkeys([
            *(pid for _, pid in sorted(usage, reverse=True)[:2]),
            *(pid for _, pid in sorted(assists, reverse=True)[:1]),
        ]))
        # If the co-star has already played the team's last observed game,
        # this isn't his return. Don't infer absences from a partial box.
        return [pid for pid in ranked if pid in active and pid not in games[-1].players]

    def costar(self, team, player_id, candidates):
        games = self.team_games.get(team, [])
        own_games = [game for game in games if player_id in game.players]
        recent = own_games[-RECENT_GAMES:]
        if len(recent) < RECENT_GAMES:
            return {}, None
        for star in candidates:
            if star == player_id:
                continue
            last_played = max((idx for idx, game in enumerate(games) if star in game.players),
                              default=-1)
            if last_played < 0:
                continue
            latest_absent_games = {id(game) for game in games[last_played + 1:]}
            if sum(id(game) in latest_absent_games for game in recent) < 2:
                continue
            with_star = [game for game in own_games[:-RECENT_GAMES] if star in game.players]
            season_earlier = own_games[:-RECENT_GAMES]
            factors = {}
            for market, attr in (("PTS", "usage"), ("AST", "assists")):
                current, recent_n, _ = _per_minute([g.players[player_id] for g in recent], attr)
                baseline, count, _ = _per_minute([g.players[player_id] for g in with_star], attr)
                if count < MIN_BASELINE_GAMES:
                    baseline, count, _ = _per_minute([g.players[player_id] for g in season_earlier], attr)
                if recent_n >= 3 and count >= MIN_BASELINE_GAMES:
                    factors[market] = dampening_factor(current, baseline)
            # Never compound adjustments for two simultaneous returns.
            if any(value < 1.0 for value in factors.values()):
                return factors, star
        return {}, None


def adjusted_values(baseline, matchup, costar):
    """Retain independent v3 PRA fit; add only its three component deltas."""
    values = {
        market: baseline[market] * matchup.get(market, 1.0) * costar.get(market, 1.0)
        for market in MARKETS if market in baseline
    }
    if "PRA" in baseline and len(values) == len(MARKETS):
        values["PRA"] = max(0.0, baseline["PRA"] + sum(
            values[market] - baseline[market] for market in MARKETS
        ))
    elif "PRA" in baseline:
        values["PRA"] = baseline["PRA"]  # no partial-component deltas
    return values
