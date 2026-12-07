"""Mock the Open-Meteo hourly response; report tests must not use the network."""
import io
import json
from urllib.parse import parse_qs, urlparse

import pytest

from scripts import nfl_stadium_weather as weather


def _game(event_id, team="BUF", kickoff="2026-12-06T21:25:00Z", **fields):
    return {
        "event_id": event_id, "home_team": team,
        "scheduled_start_utc": kickoff, **fields,
    }


def _payload(hour="2026-12-06T16:00", wind=14.9, gust=19.9, chance=49):
    return {
        "hourly": {
            "time": [hour], "wind_speed_10m": [wind], "wind_gusts_10m": [gust],
            "precipitation_probability": [chance], "precipitation": [0],
        },
    }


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
        return io.BytesIO(json.dumps(_payload(hour="2026-09-20T13:00")).encode())

    monkeypatch.setattr(weather, "urlopen", fetch)
    assert weather.weather_for_games([
        _game("giants", "NYG", "2026-09-20T17:00:00Z"),
        _game("jets", "NYJ", "2026-09-21T00:20:00Z"),
    ]) == {"giants": "Clear", "jets": "N/A"}
    assert len(requested) == 1
    assert requested[0]["start_date"] == requested[0]["end_date"] == ["2026-09-20"]
