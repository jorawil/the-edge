"""Compact game-window weather for the NFL mobile report (2026 home venues)."""
from __future__ import annotations

import json
import math
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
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


def _game_hours(value):
    try:
        utc_stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if utc_stamp.tzinfo is None:
            return ()
        # Advance in absolute time and label in ET. Include the hour containing
        # kickoff and the hour containing the game-window endpoint.
        start = utc_stamp.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        return tuple((start + timedelta(hours=i)).astimezone(EASTERN) for i in range(4))
    except (TypeError, ValueError, OverflowError):
        return ()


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


def _window_tag(samples):
    peak_wind = None
    rain = False
    complete = True
    for sample in samples:
        if sample is None:
            complete = False
            continue
        wind, gust, chance, precipitation = sample
        complete = complete and None not in sample and chance <= 100
        # Preserve the existing thresholds, but consider each hour separately.
        if (gust is not None and gust >= 20) or (wind is not None and wind >= 15):
            hour_peak = max(value for value in (wind, gust) if value is not None)
            peak_wind = hour_peak if peak_wind is None else max(peak_wind, hour_peak)
        # A measurable forecast amount also warrants the compact rain cue.
        if ((chance is not None and 50 <= chance <= 100)
                or (precipitation is not None and precipitation > 0)):
            rain = True

    warnings = []
    if peak_wind is not None:
        warnings.append(f"WIND {peak_wind:.0f}mph")
    if rain:
        warnings.append("RAIN")
    if warnings:
        return "⚠️ " + " / ".join(warnings)
    return "Clear" if complete else "N/A"


def _hour_key(hour):
    return hour.isoformat(timespec="minutes")[:16]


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
    requested = {_hour_key(hour) for hour in hours}
    return {
        stamp: tuple(_metric(hourly, field, idx) for field in HOURLY_FIELDS)
        for idx, stamp in enumerate(times)
        if isinstance(stamp, str) and stamp in requested
    }


@dataclass(frozen=True)
class WeatherConfig:
    medium_wind_mph: float = 15
    strong_wind_mph: float = 20
    medium_wind_penalty: float = 1.5
    strong_wind_penalty: float = 3.0
    precipitation_penalty: float = 1.5
    max_penalty: float = 4.5
    precipitation_probability: float = 50


DEFAULT_WEATHER_CONFIG = WeatherConfig()


def weather_adjustment(max_wind_mph, has_precipitation, *, config=DEFAULT_WEATHER_CONFIG):
    """Return a nonpositive total-only adjustment from validated conditions."""
    penalty = 0.0
    if max_wind_mph >= config.strong_wind_mph:
        penalty += config.strong_wind_penalty
    elif max_wind_mph >= config.medium_wind_mph:
        penalty += config.medium_wind_penalty
    if has_precipitation:
        penalty += config.precipitation_penalty
    return -min(penalty, config.max_penalty) if penalty else 0.0


def _window_observation(samples, config, *, require_complete):
    complete = all(
        sample is not None and None not in sample and sample[2] <= 100
        for sample in samples
    )
    if not complete:
        return ("N/A" if require_complete else _window_tag(samples)), 0.0
    peak = max(max(wind, gust) for wind, gust, _, _ in samples)
    wet = any(
        chance >= config.precipitation_probability or amount > 0
        for _, _, chance, amount in samples
    )
    tag = _window_tag(samples)
    if require_complete:
        warnings = [f"WIND {peak:.0f}mph"] if peak >= config.medium_wind_mph else []
        if wet:
            warnings.append("RAIN")
        tag = "⚠️ " + " / ".join(warnings) if warnings else "Clear"
    return tag, weather_adjustment(peak, wet, config=config)


def weather_observations_for_games(games, *, config=DEFAULT_WEATHER_CONFIG):
    """Return event-ID -> (weather label, total adjustment) from one forecast fetch.

    N/A means no complete observation; a valid Clear/Dome can have a zero
    adjustment. Without a confirmed open roof, treat retractable venues as Dome.
    """
    return _weather_for_games(games, config, require_complete=True)


def weather_for_games(games):
    """Return the existing display-only weather tags, including partial alerts."""
    return {
        event_id: label for event_id, (label, _) in
        _weather_for_games(games, DEFAULT_WEATHER_CONFIG, require_complete=False).items()
    }


def _weather_for_games(games, config, *, require_complete):
    result, outdoor = {}, defaultdict(list)
    for game in games:
        event_id = game.get("event_id")
        if event_id is None:
            continue
        result[event_id] = ("N/A", 0.0)
        if game.get("neutral_site") or game.get("neutralSite"):
            continue
        team = str(game.get("home_team") or "").strip().upper()
        stadium = NFL_HOME_STADIUMS.get(TEAM_ALIASES.get(team, team))
        if not stadium:
            continue
        latitude, longitude, roof = stadium
        roof_status = str(game.get("roof_status") or "").strip().lower()
        if roof == "dome" or (roof == "retractable" and roof_status != "open"):
            result[event_id] = ("Dome", 0.0)
            continue
        hours = _game_hours(game.get("scheduled_start_utc"))
        if hours:
            outdoor[(latitude, longitude)].append((event_id, hours))

    if outdoor:
        def forecast(item):
            location, games_at_location = item
            observations = _site_forecasts(
                location, [hour for _, hours in games_at_location for hour in hours],
            )
            return {
                event_id: _window_observation(
                    tuple(observations.get(_hour_key(hour)) for hour in hours),
                    config, require_complete=require_complete,
                )
                for event_id, hours in games_at_location
            }

        with ThreadPoolExecutor(max_workers=min(8, len(outdoor))) as pool:
            for locations in pool.map(forecast, outdoor.items()):
                result.update(locations)
    return result
