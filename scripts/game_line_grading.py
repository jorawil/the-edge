"""Read-only comparison of fair game projections with archived ESPN lines."""
from __future__ import annotations

import gzip
import math
import shutil
import sqlite3
import tempfile
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from .nfl_weather_archive import load_weather, weather_adjusted_game
else:
    from nfl_weather_archive import load_weather, weather_adjusted_game

MODEL = "game-outcomes-v1"
EDGE_BUCKET = 2.0
# Guard against float representation errors at nominal pushes and thresholds.
EPSILON = 1e-9
SPORTS = ("nba", "nfl")
LINE_FIELDS = (("market_home_spread", "spread_captured_at_utc"),
               ("market_total", "total_captured_at_utc"))


def _time(value):
    try:
        parsed = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if not isinstance(value, bool) and math.isfinite(number) else None


def matched_market_line(fair, market, *, as_of=None):
    """Accept only a pregame line for the same event, teams, and start time."""
    if not market:
        return None
    if any(fair.get(key) != market.get(key) for key in ("sport", "home_team", "away_team")):
        return None
    if str(fair.get("event_id")) != str(market.get("event_id")):
        return None
    start = _time(fair.get("scheduled_start_utc"))
    if start is None or start != _time(market.get("scheduled_start_utc")):
        return None
    valid = dict(market)
    for field, capture_field in LINE_FIELDS:
        captured = _time(market.get(capture_field, market.get("captured_at_utc")))
        value = _number(market.get(field))
        if (captured is None or captured >= start or as_of is not None and captured > as_of
                or field == "market_total" and value is not None and value <= 0):
            value = None
        valid[field] = value
    return valid if any(valid[field] is not None for field, _ in LINE_FIELDS) else None


def game_line_deltas(fair, market):
    """Signed spread edge points to home (+) or away (-); total to over/under."""
    market = market or {}
    spread = _number(market.get("market_home_spread"))
    total = _number(market.get("market_total"))
    fair_spread = _number(fair.get("fair_home_spread"))
    fair_total = _number(fair.get("projected_total"))
    return (
        spread - fair_spread if spread is not None and fair_spread is not None else None,
        fair_total - total if total is not None and fair_total is not None else None,
    )


def settle_game_line(edge, actual_vs_market):
    if edge is None or abs(edge) <= EPSILON or actual_vs_market is None:
        return None  # No direction or no score: not a pick.
    if abs(actual_vs_market) <= EPSILON:
        return "P"
    return "W" if (edge > 0) == (actual_vs_market > 0) else "L"


def _final_forecasts(path, first, end, as_of):
    if not path.is_file():
        return
    with tempfile.TemporaryDirectory(prefix="edge-game-card-") as tmp:
        db = Path(tmp) / "games.sqlite"
        with gzip.open(path, "rb") as src, db.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            for row in conn.execute("""
                SELECT f.forecast_id, f.sport, f.event_id, f.home_team, f.away_team,
                       f.scheduled_start_utc, f.fair_home_spread, f.projected_total,
                       f.forecast_timestamp, r.retrieved_at, r.result_id,
                       r.actual_margin, r.actual_total
                FROM game_forecasts AS f JOIN game_results AS r
                    ON r.sport = f.sport AND r.event_id = f.event_id
                WHERE f.model_version = :model AND f.sport IN ('nba', 'nfl')
                  AND julianday(f.scheduled_start_utc) >= julianday(:first)
                  AND julianday(f.scheduled_start_utc) < julianday(:end)
                  AND julianday(f.forecast_timestamp) < julianday(f.scheduled_start_utc)
                  AND julianday(f.input_cutoff_timestamp) <= julianday(f.forecast_timestamp)
                  AND r.status = 'final'
                  AND julianday(r.retrieved_at) > julianday(f.scheduled_start_utc)
                  AND julianday(r.retrieved_at) <= julianday(:as_of)
                  AND NOT EXISTS (
                      SELECT 1 FROM game_results AS newer
                      WHERE newer.supersedes_result_id = r.result_id
                        AND julianday(newer.retrieved_at) <= julianday(:as_of)
                  )
            """, {"model": MODEL, "first": first.isoformat(), "end": end.isoformat(),
                  "as_of": as_of.isoformat()}):
                yield dict(row)


def _game_line_groups(root, markets, first, end, as_of):
    selected = {}
    for fair in _final_forecasts(root / "forecasts" / "game_outcomes.sqlite.gz", first, end, as_of):
        key = (fair["sport"], str(fair["event_id"]))
        market = matched_market_line(fair, markets.get(key), as_of=as_of)
        forecast_at, retrieved = _time(fair["forecast_timestamp"]), _time(fair["retrieved_at"])
        if not market or forecast_at is None or retrieved is None:
            continue
        order = (forecast_at, retrieved, fair["forecast_id"], fair["result_id"])
        if key not in selected or order > selected[key][0]:
            selected[key] = (order, fair, market)

    weather = load_weather(root)
    groups = defaultdict(list)
    for (sport, _), (_, fair, market) in selected.items():
        adjusted, _ = weather_adjusted_game(fair, weather, as_of)
        spread_edge, total_edge = game_line_deltas(adjusted, market)
        margin, actual_total = _number(fair["actual_margin"]), _number(fair["actual_total"])
        spread, total = market["market_home_spread"], market["market_total"]
        for label, edge, actual in (
            ("ATS", spread_edge, margin + spread if margin is not None and spread is not None else None),
            ("O/U", total_edge, actual_total - total if actual_total is not None and total is not None else None),
        ):
            settled = settle_game_line(edge, actual)
            if settled:
                groups[(sport, label)].append((edge, settled))
    return groups


def _record(picks):
    decisions = [result for _, result in picks]
    wins, losses, pushes = (decisions.count(result) for result in ("W", "L", "P"))
    pct = f"{wins / (wins + losses):.0%}" if wins + losses else "N/A"
    return f"{wins}-{losses}-{pushes} · {pct}"


def game_line_scorecard(root, markets, first, end, as_of):
    try:
        groups = _game_line_groups(root, markets, first, end, as_of) if markets else {}
        unavailable = False
    except (OSError, EOFError, sqlite3.Error):
        groups = {}
        unavailable = True
    lines = [
        "", "## Game Lines (ATS & O/U)", "",
        "Latest pregame ESPN line vs. latest pregame fair line. Win % excludes pushes; zero edge is no pick. NFL totals use archived pre-kickoff weather when available.", "",
        "| Market | All W-L-P · Win % | Abs Δ ≥2 W-L-P · Win % |",
        "| --- | ---: | ---: |",
    ]
    for sport in SPORTS:
        for label in ("ATS", "O/U"):
            picks = groups.get((sport, label), ())
            high = [pick for pick in picks if abs(pick[0]) >= EDGE_BUCKET - EPSILON]
            lines.append(f"| {sport.upper()} {label} | {_record(picks)} | {_record(high)} |")
    if unavailable:
        lines.extend(["", "Game-outcome archive unavailable; prop grades are unaffected."])
    elif not groups:
        lines.extend(["", "No eligible final games with archived pregame lines yet."])
    return lines
