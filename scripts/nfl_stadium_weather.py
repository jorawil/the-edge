"""Compact kickoff weather for the NFL mobile report (2026 home venues)."""
from __future__ import annotations

import json
import math
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import urlopen
from zoneinfo import ZoneInfo

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
EASTERN = ZoneInfo("America/New_York")
HOURLY_FIELDS = ("wind_speed_10m", "wind_gusts_10m", "precipitation_probability",
                 "precipitation")

# Stadium coordinates describe field locations, not team offices. A covered
# playing field, including retractable venues with no roof-status feed, is
# displayed as Dome. SoFi and MetLife each serve two franchises.
NFL_HOME_STADIUMS = {
    "ARI": (33.5276, -112.2626, "retractable"),  # State Farm Stadium
    "ATL": (33.7554, -84.4008, "retractable"),   # Mercedes-Benz Stadium
    "BAL": (39.2780, -76.6228, "open"),          # M&T Bank Stadium
    "BUF": (42.7731, -78.7922, "open"),          # New Highmark Stadium (2026)
    "CAR": (35.2258, -80.8528, "open"),          # Bank of America Stadium
    "CHI": (41.8623, -87.6167, "open"),          # Soldier Field
    "CIN": (39.0954, -84.5161, "open"),          # Paycor Stadium
    "CLE": (41.5061, -81.6995, "open"),          # Huntington Bank Field
    "DAL": (32.7473, -97.0945, "retractable"),   # AT&T Stadium
    "DEN": (39.7439, -105.0201, "open"),         # Empower Field at Mile High
    "DET": (42.3400, -83.0456, "dome"),          # Ford Field
    "GB": (44.5013, -88.0622, "open"),           # Lambeau Field
    "HOU": (29.6847, -95.4107, "retractable"),   # NRG Stadium
    "IND": (39.7601, -86.1639, "retractable"),   # Lucas Oil Stadium
    "JAX": (30.3239, -81.6375, "open"),          # EverBank Stadium (2026)
    "KC": (39.0489, -94.4839, "open"),           # Arrowhead Stadium
    "LAC": (33.9535, -118.3392, "dome"),         # SoFi Stadium
    "LAR": (33.9535, -118.3392, "dome"),         # SoFi Stadium
    "LV": (36.0908, -115.1830, "dome"),          # Allegiant Stadium
    "MIA": (25.9580, -80.2389, "open"),          # Hard Rock Stadium
    "MIN": (44.9738, -93.2581, "dome"),          # U.S. Bank Stadium
    "NE": (42.0909, -71.2643, "open"),           # Gillette Stadium
    "NO": (29.9511, -90.0812, "dome"),           # Caesars Superdome
    "NYG": (40.8135, -74.0745, "open"),          # MetLife Stadium
    "NYJ": (40.8135, -74.0745, "open"),          # MetLife Stadium
    "PHI": (39.9008, -75.1675, "open"),          # Lincoln Financial Field
    "PIT": (40.4468, -80.0158, "open"),          # Acrisure Stadium
    "SEA": (47.5952, -122.3316, "open"),         # Lumen Field
    "SF": (37.4030, -121.9700, "open"),          # Levi's Stadium
    "TB": (27.9759, -82.5033, "open"),           # Raymond James Stadium
    "TEN": (36.1665, -86.7713, "open"),          # Nissan Stadium (through 2026)
    "WSH": (38.9077, -76.8645, "open"),          # Northwest Stadium
}
TEAM_ALIASES = {"ARZ": "ARI", "GNB": "GB", "JAC": "JAX", "KAN": "KC",
                "LA": "LAR", "LVR": "LV", "NWE": "NE", "NOR": "NO",
                "SFO": "SF", "TAM": "TB", "WAS": "WSH"}


def _kickoff_hour(value):
    try:
        utc_stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if utc_stamp.tzinfo is None:
            return None
        return utc_stamp.astimezone(EASTERN).replace(minute=0, second=0, microsecond=0)
    except (TypeError, ValueError, OverflowError):
        return None


def _metric(hourly, key, idx):
    values = hourly.get(key)
    if not isinstance(values, list) or idx >= len(values):
        return None
    value = values[idx]
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        return None
    try:
        return value if math.isfinite(value) and value >= 0 else None
    except OverflowError:
        return None


def _hour_tag(hourly, idx):
    wind = _metric(hourly, "wind_speed_10m", idx)
    gust = _metric(hourly, "wind_gusts_10m", idx)
    chance = _metric(hourly, "precipitation_probability", idx)
    if None in (wind, gust, chance) or chance > 100:
        return "N/A"

    warnings = []
    if gust >= 20 or wind >= 15:
        warnings.append(f"WIND {max(wind, gust):.0f}mph")
    if chance >= 50:
        warnings.append("RAIN")
    return "⚠️ " + " / ".join(warnings) if warnings else "Clear"


def _site_forecasts(location, hours):
    """Fetch one bounded range per venue and index its response by ET hour."""
    latitude, longitude = location
    dates = sorted({hour.date().isoformat() for hour in hours})
    query = urlencode({
        "latitude": latitude, "longitude": longitude,
        "hourly": ",".join(HOURLY_FIELDS), "wind_speed_unit": "mph",
        "timezone": "America/New_York", "start_date": dates[0], "end_date": dates[-1],
    })
    try:
        with urlopen(f"{OPEN_METEO_URL}?{query}", timeout=4) as response:
            payload = json.loads(response.read(1024 * 1024))
    except (OSError, ValueError, HTTPException):
        return {}
    hourly = payload.get("hourly") if isinstance(payload, dict) and not payload.get("error") else None
    times = hourly.get("time") if isinstance(hourly, dict) else None
    if not isinstance(times, list):
        return {}
    requested = {hour.isoformat(timespec="minutes")[:16] for hour in hours}
    return {
        stamp: _hour_tag(hourly, idx) for idx, stamp in enumerate(times)
        if isinstance(stamp, str) and stamp in requested
    }


def weather_for_games(games):
    """Return an event-ID -> tag map, assuming the home venue unless marked neutral.

    The game-outcome archive does not record alternative venues. When callers
    have explicit neutral-site metadata, skip the home lookup rather than
    showing the wrong city's forecast.
    """
    result, outdoor = {}, defaultdict(list)
    for game in games:
        event_id = game.get("event_id")
        if event_id is None:
            continue
        result[event_id] = "N/A"
        if game.get("neutral_site") or game.get("neutralSite"):
            continue
        team = str(game.get("home_team") or "").strip().upper()
        stadium = NFL_HOME_STADIUMS.get(TEAM_ALIASES.get(team, team))
        if not stadium:
            continue
        latitude, longitude, roof = stadium
        if roof != "open":
            result[event_id] = "Dome"
            continue
        hour = _kickoff_hour(game.get("scheduled_start_utc"))
        if hour is not None:
            outdoor[(latitude, longitude)].append((event_id, hour))

    if outdoor:
        def forecast(item):
            location, games_at_location = item
            tags = _site_forecasts(location, [hour for _, hour in games_at_location])
            return {
                event_id: tags.get(hour.isoformat(timespec="minutes")[:16], "N/A")
                for event_id, hour in games_at_location
            }

        with ThreadPoolExecutor(max_workers=min(8, len(outdoor))) as pool:
            for locations in pool.map(forecast, outdoor.items()):
                result.update(locations)
    return result
