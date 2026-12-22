"""NFL-only role recency and team volume constraints for pregame snapshots."""
from __future__ import annotations

from math import isfinite
from statistics import mean
from .timeutil import parse_aware_datetime

# A player's two most recent known appearances should dominate high-variance
# opportunities, not erase the older efficiency sample. Backfield roles can
# change immediately when a starter returns.
RB_RECENT_WEIGHT = 0.9
REC_YARD_TOLERANCE = 1.05
UNAVAILABLE = {"o", "out", "i r", "inactive", "injured reserve", "ir", "suspended",
               "physically unable to perform", "pup", "non football injury", "nfi"}
RB_MARKETS = ("RUSH_YDS", "REC_YDS", "REC")


def status_key(status):
    return " ".join(str(status or "").lower().replace("-", " ").split())


def recent_offensive_appearances(games, before_event_time):
    """Index latest two appearances from raw NFL boxes, even negative-yard games."""
    cutoff = parse_aware_datetime(before_event_time)
    if cutoff is None:
        return {}
    appearances = {}
    eligible = []
    for event_id, game in games.items():
        if not isinstance(game, dict) or game.get("season_type_id") != 2:
            continue
        when = parse_aware_datetime(game.get("date_utc"))
        if when is not None and when < cutoff:
            eligible.append((when, str(event_id), game))
    for _, _, game in sorted(eligible, key=lambda row: row[:2]):
        players = {}
        for row in game.get("players") or []:
            if not isinstance(row, dict) or row.get("dnp") or row.get("athlete_id") is None:
                continue
            category = row.get("category")
            if category not in {"passing", "rushing", "receiving"} or not row.get("team"):
                continue
            identity = (str(row["athlete_id"]), row["team"])
            values = players.setdefault(identity, {"RUSH_YDS": 0.0, "REC_YDS": 0.0, "REC": 0.0})
            if category == "passing":
                continue
            raw = (row.get("stats") or {}).get("rushingAttempts" if category == "rushing" else "receivingTargets")
            try:
                value = float(raw)
                if isinstance(raw, bool) or not isfinite(value) or value < 0:
                    value = None
            except (TypeError, ValueError):
                value = None
            if category == "rushing":
                values["RUSH_YDS"] = value
            else:
                values["REC_YDS"] = values["REC"] = value
        for identity, values in players.items():
            appearances.setdefault(identity, []).append(values)
            appearances[identity] = appearances[identity][-2:]
    return appearances


def recent_rb_opportunity(market, history, appearances):
    """Weight two evidenced recent offensive appearances, without inventing DNPs."""
    if len(appearances) < 2 or not history:
        return None
    opportunities = [row.get(market) for row in appearances[-2:]]
    if any(value is None for value in opportunities):
        return None
    older_average = mean(row["opportunity"] for row in history)
    return RB_RECENT_WEIGHT * mean(opportunities) + (1 - RB_RECENT_WEIGHT) * older_average


def active_depth(chart, ruled_out):
    return {pid: (role, rank, status) for pid, (role, rank, status) in chart.items()
            if pid not in ruled_out and status_key(status) not in UNAVAILABLE}


def starting_qb_id(active):
    qbs = sorted((rank, pid) for pid, (role, rank, _) in active.items()
                 if role == "QB" and isinstance(rank, int) and rank >= 0)
    return qbs[0][1] if qbs else None


def reconcile_receiving_yards(snapshots, active):
    """Cap receiver yardage to the verified first available QB's forecast.

    Do not select the largest passing forecast or invent a zero when an active
    starter lacks enough history. Unknown depth roles are left alone as QB
    candidates, but their generated receiving yards still count in the total.
    """
    qb = starting_qb_id(active)
    if qb is None:
        return False
    passing = next((row["projected_value"] for row in snapshots
                    if row["player_id"] == qb and row["market"] == "PASS_YDS"), None)
    if passing is None or not isfinite(passing) or passing <= 0:
        return False
    receivers = [row for row in snapshots if row["market"] == "REC_YDS"]
    total = sum(row["projected_value"] for row in receivers)
    if total <= REC_YARD_TOLERANCE * passing:
        return False
    scale = passing / total
    for row in receivers:
        row["pre_reconciliation_projected_value"] = row["projected_value"]
        row["projected_value"] *= scale
        # Keep point estimate = opportunity x efficiency. Catch/target
        # opportunity is unchanged; the yards-per-target expectation is scaled.
        if row.get("projected_efficiency") is not None:
            row["projected_efficiency"] *= scale
        row["receiver_yards_scale"] = scale
        row["receiver_yards_qb_id"] = qb
        row["warnings"].append("NFL team receiving yards reconciled to active QB passing yards")
    return True
