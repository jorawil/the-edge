"""Mock the Open-Meteo hourly response; report tests must not use the network."""
import io
import json
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest

from scripts import nfl_stadium_weather as weather


def _game(event_id, team="BUF", kickoff="2026-12-06T21:25:00Z", **fields):
    return {
        "event_id": event_id, "home_team": team,
        "scheduled_start_utc": kickoff, **fields,
    }


def _window(hour, sample):
    start = datetime.fromisoformat(hour)
    return [((start + timedelta(hours=i)).isoformat(timespec="minutes"), *sample)
            for i in range(4)]


def _payload(hour="2026-12-06T16:00", wind=14.9, gust=19.9, chance=49, *, rows=None):
    if rows is None:
        rows = _window(hour, (wind, gust, chance, 0))
    return {"hourly": {key: [row[i] for row in rows]
                       for i, key in enumerate(("time", *weather.HOURLY_FIELDS))}}


def test_all_nfl_teams_covered_and_shared_venues_match():
    expected = set("ARI ATL BAL BUF CAR CHI CIN CLE DAL DEN DET GB HOU IND JAX KC LAC LAR LV "
                   "MIA MIN NE NO NYG NYJ PHI PIT SEA SF TB TEN WSH".split())
    assert set(weather.NFL_HOME_STADIUMS) == expected
    assert weather.NFL_HOME_STADIUMS["LAR"] == weather.NFL_HOME_STADIUMS["LAC"]
    assert weather.NFL_HOME_STADIUMS["NYG"] == weather.NFL_HOME_STADIUMS["NYJ"]
    assert weather.NFL_HOME_STADIUMS["BUF"][2] == "open"
    assert weather.NFL_HOME_STADIUMS["DAL"][2] == "retractable"


@pytest.mark.parametrize(("wind", "gust", "chance", "label"), [
    (14.9, 19.9, 49, "Clear"),
    (15, 16, 0, "⚠️ WIND 16mph"),
    (10, 20, 0, "⚠️ WIND 20mph"),
    (10, 15, 50, "⚠️ RAIN"),
    (15, 28, 50, "⚠️ WIND 28mph / RAIN"),
    (None, 15, 0, "N/A"),
    (10, 15, 101, "N/A"),
])
def test_weather_thresholds_and_et_kickoff(monkeypatch, wind, gust, chance, label):
    def fetch(url, *, timeout):
        endpoint = urlparse(url)
        assert endpoint.scheme == "https"
        assert endpoint.netloc == "api.open-meteo.com"
        assert endpoint.path == "/v1/forecast"
        qs = parse_qs(endpoint.query)
        assert qs["timezone"] == ["America/New_York"]
        assert qs["wind_speed_unit"] == ["mph"]
        assert qs["hourly"] == [",".join(weather.HOURLY_FIELDS)]
        assert qs["start_date"] == qs["end_date"] == ["2026-12-06"]
        assert 0 < timeout <= 5
        return io.BytesIO(json.dumps(_payload(wind=wind, gust=gust, chance=chance)).encode())

    monkeypatch.setattr(weather, "urlopen", fetch)
    assert weather.weather_for_games([_game("buf")]) == {"buf": label}


def test_preserves_clear_dome_unknown_and_neutral_without_network_fallback(monkeypatch):
    calls = []

    def fetch(url, *, timeout):
        calls.append(url)
        raise TimeoutError("weather service timed out")

    monkeypatch.setattr(weather, "urlopen", fetch)
    games = [
        _game("nw", "WAS"),
        _game("dal", "DAL"),
        _game("det", "DET"),
        _game("neutral", "NYJ", neutral_site=True),
        _game("bad-time", "KC", "not a date"),
        _game("unknown-home", "unknown"),
    ]
    assert weather.weather_for_games(games) == {
        "nw": "N/A", "dal": "Dome", "det": "Dome", "neutral": "N/A",
        "bad-time": "N/A", "unknown-home": "N/A",
    }
    assert len(calls) == 1


@pytest.mark.parametrize("reply", [
    b"<html>not JSON</html>", b"null", b'{"error":true}', b'{"hourly":{"time":[null]}}',
    b'{"hourly":{"time":["2026-12-06T16:00"],"wind_speed_10m":[6]}}',
    json.dumps(_payload(hour="2026-12-06T21:00")).encode(),
])
def test_bad_response_or_missing_hour_is_na(monkeypatch, reply):
    monkeypatch.setattr(weather, "urlopen", lambda *a, **k: io.BytesIO(reply))
    assert weather.weather_for_games([_game("buf")]) == {"buf": "N/A"}


def test_shared_stadium_uses_one_request_across_multiple_dates(monkeypatch):
    requested = []

    def fetch(url, *, timeout):
        requested.append(parse_qs(urlparse(url).query))
        rows = _window("2026-09-20T13:00", (6, 12, 0, 0))
        rows += _window("2026-09-20T20:00", (13, 32, 55, 0))
        return io.BytesIO(json.dumps(_payload(rows=rows)).encode())

    monkeypatch.setattr(weather, "urlopen", fetch)
    assert weather.weather_for_games([
        _game("giants", "NYG", "2026-09-20T17:00:00Z"),
        _game("jets", "NYJ", "2026-09-21T00:20:00Z"),
    ]) == {"giants": "Clear", "jets": "⚠️ WIND 32mph / RAIN"}
    assert len(requested) == 1
    assert requested[0]["start_date"] == requested[0]["end_date"] == ["2026-09-20"]


def test_peak_weather_across_midnight_and_outside_window_excluded(monkeypatch):
    rows = [
        ("2026-12-06T20:00", 22, 60, 100, 12),  # before kickoff hour
        ("2026-12-06T21:00", 5, 8, 0, 0),
        ("2026-12-06T22:00", 12, 23, 0, 0),
        ("2026-12-06T23:00", 8, 12, 35, 0.2),  # measurable precipitation
        ("2026-12-07T00:00", 18, 34, 0, 0),  # last included hour and wind peak
        ("2026-12-07T01:00", 30, 71, 100, 9),  # after the full window
    ]

    def fetch(url, *, timeout):
        qs = parse_qs(urlparse(url).query)
        assert qs["start_date"] == ["2026-12-06"]
        assert qs["end_date"] == ["2026-12-07"]
        return io.BytesIO(json.dumps(_payload(rows=rows)).encode())

    monkeypatch.setattr(weather, "urlopen", fetch)
    assert weather.weather_for_games([_game("buf", kickoff="2026-12-07T02:15:00Z")]) == {
        "buf": "⚠️ WIND 34mph / RAIN",
    }


@pytest.mark.parametrize(("gust", "expected"), [(12, "N/A"), (26, "⚠️ WIND 26mph")])
def test_partial_forecast_is_not_clear_and_preserves_known_warning(monkeypatch, gust, expected):
    rows = [("2026-12-06T18:00", 7, gust, 12, 0)]
    monkeypatch.setattr(weather, "urlopen", lambda *a, **k: io.BytesIO(
        json.dumps(_payload(rows=rows)).encode(),
    ))
    assert weather.weather_for_games([_game("buf")]) == {"buf": expected}


@pytest.mark.parametrize(("wind", "wet", "expected"), [
    (14.99, False, 0.0), (15, False, -1.5), (19.99, True, -3.0),
    (20, False, -3.0), (25, True, -4.5), (0, True, -1.5),
])
def test_total_adjustment_thresholds(wind, wet, expected):
    assert weather.weather_adjustment(wind, wet) == expected


def test_total_adjustment_config_is_injectable_and_capped():
    config = weather.WeatherConfig(strong_wind_penalty=5, max_penalty=2)
    assert weather.weather_adjustment(20, True, config=config) == -2


def test_observation_one_fetch_late_weather_and_retractable_roofs(monkeypatch):
    calls = []
    rows = _window("2026-12-06T16:00", (8, 12, 0, 0))
    rows[-1] = (rows[-1][0], 15, 25, 20, 1)

    def fetch(url, *, timeout):
        calls.append(url)
        return io.BytesIO(json.dumps(_payload(rows=rows)).encode())

    monkeypatch.setattr(weather, "urlopen", fetch)
    assert weather.weather_observations_for_games([
        _game("outside"), _game("closed", "DAL", roof_status="closed"),
        _game("unknown", "DAL"), _game("open", "DAL", roof_status="open"),
        _game("dome", "DET", roof_status="open"),
    ]) == {
        "outside": ("⚠️ WIND 25mph / RAIN", -4.5),
        "open": ("⚠️ WIND 25mph / RAIN", -4.5),
        "closed": ("Dome", 0.0), "unknown": ("Dome", 0.0), "dome": ("Dome", 0.0),
    }
    assert len(calls) == 2


def test_partial_window_is_na_for_adjustment_but_preserves_partial_display(monkeypatch):
    rows = _window("2026-12-06T16:00", (25, 28, 0, 0))[:1]
    monkeypatch.setattr(weather, "urlopen", lambda *a, **k: io.BytesIO(
        json.dumps(_payload(rows=rows)).encode()
    ))
    assert weather.weather_for_games([_game("buf")]) == {"buf": "⚠️ WIND 28mph"}
    assert weather.weather_observations_for_games([_game("buf")]) == {"buf": ("N/A", 0.0)}
