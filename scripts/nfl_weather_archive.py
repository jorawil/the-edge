"""Point-in-time Open-Meteo adjustments shared by the NFL sheet and scorecard."""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timedelta, timezone
from tempfile import NamedTemporaryFile

WEATHER_ARCHIVE = "forecasts/nfl_pregame_weather.json"
SOURCE = "Open-Meteo"
IDENTITY = ("home_team", "away_team", "scheduled_start_utc")


def _time(value):
    try:
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value.astimezone(timezone.utc) if value.tzinfo else None
    except (AttributeError, ValueError, OverflowError):
        return None


def load_weather(root):
    try:
        with (root / WEATHER_ARCHIVE).open(encoding="utf-8") as source:
            rows = json.load(source)
    except (OSError, ValueError):
        return {}
    return rows if isinstance(rows, dict) else {}


def matched_weather(game, rows, as_of):
    """Select only a pre-kickoff capture for the exact game and start time."""
    if game.get("sport") != "nfl" or game.get("neutral_site"):
        return None
    event = str(game.get("event_id") or "")
    row = rows.get(event)
    if not event or not isinstance(row, dict) or row.get("source") != SOURCE:
        return None
    if any(row.get(key) != game.get(key) for key in IDENTITY[:2]):
        return None
    start = _time(game.get("scheduled_start_utc"))
    captured = _time(row.get("captured_at_utc"))
    if (not start or start != _time(row.get("scheduled_start_utc"))
            or not captured or captured >= start or captured > as_of):
        return None
    tag, points = row.get("tag"), row.get("total_adjustment")
    if (not isinstance(tag, str) or not tag or tag == "N/A" or isinstance(points, bool)
            or not isinstance(points, (float, int)) or not (-50 <= points <= 0)
            or tag == "Dome" and points != 0):
        return None
    return row


def weather_adjusted_game(game, rows, as_of):
    """Apply the archived point adjustment once, leaving the baseline untouched."""
    row = matched_weather(game, rows, as_of)
    if row is None:
        return game, "N/A"
    points, tag = row["total_adjustment"], row["tag"]
    baseline = game.get("projected_total")
    if points and isinstance(baseline, (float, int)) and math.isfinite(baseline):
        return {**game, "projected_total": round(baseline + points, 4)}, f"{tag} ({points:+.1f})"
    return game, tag


def capture_weather(root, games, *, observe, clock):
    """Refresh only upcoming games; reject any response received at/after kickoff."""
    rows = load_weather(root)
    started = clock()
    upcoming = [
        game for game in games if game.get("sport") == "nfl" and game.get("event_id")
        and (kickoff := _time(game.get("scheduled_start_utc"))) and started < kickoff
    ]
    if not upcoming:
        return rows
    observed = observe(upcoming)
    captured = clock()
    updated = dict(rows)
    for game in upcoming:
        event = str(game["event_id"])
        observation = observed.get(game["event_id"])
        if observation is None:
            continue
        tag, points = observation
        row = {key: game.get(key) for key in IDENTITY}
        row.update(source=SOURCE, tag=tag, total_adjustment=points, captured_at_utc=captured.isoformat())
        if matched_weather(game, {event: row}, captured) is None:
            continue
        old = updated.get(event)
        if (matched_weather(game, updated, datetime.max.replace(tzinfo=timezone.utc))
                and _time(old.get("captured_at_utc")) > captured):
            continue
        updated[event] = row
    if updated == rows:
        return rows
    # Retain a month of captures, longer than the scorecard's 14-day window.
    cutoff = captured - timedelta(days=31)
    updated = {
        key: row for key, row in updated.items()
        if isinstance(row, dict) and (start := _time(row.get("scheduled_start_utc"))) and start >= cutoff
    }
    path = root / WEATHER_ARCHIVE
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as target:
        temporary = target.name
        try:
            json.dump(updated, target, indent=2, sort_keys=True, allow_nan=False)
            target.write("\n")
            target.close()
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return updated
