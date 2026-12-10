import importlib
import sqlite3
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError

import pytest

REPO = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 2, 1, 15, tzinfo=timezone.utc)
DAY = date(2026, 12, 1)


@pytest.fixture
def collector(monkeypatch):
    # CI uses bare pytest and only installs betting_model as a package.
    monkeypatch.syspath_prepend(str(REPO))
    module = importlib.import_module("scripts.collect_nba_pregame_lineups")

    def unexpected_request(url, **kwargs):
        pytest.fail(f"Unexpected network request to {url}")

    monkeypatch.setattr(module, "fetch_json", unexpected_request)
    monkeypatch.setattr(module, "utc_now", lambda: NOW)
    return module


def athlete(pid, name=None):
    return {"id": str(pid), "displayName": name or f"Player {pid}"}


def depth_chart(*positions):
    return {"depthchart": [{"positions": {
        key: {"athletes": [athlete(pid) for pid in row]}
        for key, row in zip(("pg", "sg", "sf", "pf", "c"), positions)
    }}]}


def event(event_id, state="pre", name="STATUS_SCHEDULED", tipoff=None):
    status = {"state": state, "name": name, "completed": state == "post"}
    return {
        "id": event_id,
        "date": (tipoff or NOW + timedelta(hours=1)).isoformat(),
        "status": {"type": status},
        "competitions": [{"competitors": [
            {"homeAway": "home", "team": {"id": "1", "abbreviation": "IND"}},
            {"homeAway": "away", "team": {"id": "2", "abbreviation": "CHI"}},
        ]}],
    }


def mock_slate(collector, monkeypatch, events, summaries=None):
    requested = []
    payloads = {
        "scoreboard?dates=20261201": {"events": events},
        "injuries": {"injuries": []},
        "teams/1/depthcharts": depth_chart((1, 2), (3, 4)),
        "teams/1/injuries": {},
        "teams/2/depthcharts": depth_chart((6, 7), (8, 9)),
        "teams/2/injuries": {},
        **(summaries or {}),
    }

    def fetch(url):
        path = url.removeprefix(f"{collector.ESPN}/")
        requested.append(path)
        return payloads[path]

    monkeypatch.setattr(collector, "fetch_json", fetch)
    return requested


def test_eastern_date_rollover_and_override(collector):
    assert collector.slate_date(NOW) == DAY
    assert collector.slate_date(datetime(2026, 7, 2, 3, 59, tzinfo=timezone.utc)) == date(2026, 7, 1)
    assert collector.slate_date(NOW, "2026-12-03") == date(2026, 12, 3)
    with pytest.raises(ValueError):
        collector.slate_date(NOW, "20261203")


def test_out_starter_promotes_available_backup_and_reserves_other_slot_heads(collector):
    depth = depth_chart((1, 2, 3), (2, 4), (5, 3), (6, 7), (8, 9))
    injury = {
        "id": "999",
        "athlete": {
            "displayName": "Player 1",
            "links": [{"href": "https://www.espn.com/nba/player/_/id/1/player-one"}],
        },
        "status": "Out",
        "shortComment": "Ankle",
    }
    league = {"injuries": [{"id": "1", "injuries": [injury]}]}
    summary = {"injuries": [{"team": {"id": "1"}, "injuries": [
        {"athlete": athlete(2), "status": "Questionable"}
    ]}]}
    players = {row[0]: row[1:] for row in collector.team_players("1", summary, depth, {}, league, True)}

    assert players["1"] == ("Player 1", "OUT", "Ankle", "out", "projected_depth_chart")
    assert players["2"][1:] == ("QUESTIONABLE", "", "starter", "projected_depth_chart")
    assert players["3"][-2:] == ("starter", "projected_depth_chart")
    assert players["4"][-2:] == ("bench", "projected_depth_chart")
    assert {pid for pid, row in players.items() if row[-2] == "starter"} == {"2", "3", "5", "6", "8"}
    assert "999" not in players


def test_pregame_starter_flag_replaces_projection_only_before_tip(collector):
    depth = depth_chart((1, 2), (3, 2, 4))
    summary = {"boxscore": {"players": [{"team": {"id": "1"}, "statistics": [{"athletes": [
        {"athlete": athlete(2), "starter": True},
        {"athlete": athlete(1), "starter": False},
    ]}]}]}}
    pre = {row[0]: row[-2:] for row in collector.team_players("1", summary, depth, {}, {}, True)}
    assert pre == {
        "1": ("bench", "projected_depth_chart"),
        "2": ("starter", "confirmed_pregame"),
        "3": ("starter", "projected_depth_chart"),
        "4": ("bench", "projected_depth_chart"),
    }
    post = {row[0]: row[-2:] for row in collector.team_players("1", summary, depth, {}, {}, False)}
    assert post["1"] == ("starter", "projected_depth_chart")
    assert post["2"] == ("bench", "projected_depth_chart")


def test_strict_pregame_filter_and_explicit_include_started(collector, monkeypatch):
    events = [
        event("future"),
        event("live", "in", "STATUS_IN_PROGRESS"),
        event("final", "post", "STATUS_FINAL"),
        event("past-tip", tipoff=NOW),
        event("started-during-fetch"),
        event("postponed", name="STATUS_POSTPONED"),
        event("next-slate", tipoff=NOW + timedelta(days=1)),
    ]
    summaries = {
        f"summary?event={event_id}": {}
        for event_id in ("future", "live", "final", "past-tip")
    }
    summaries["summary?event=started-during-fetch"] = {
        "header": {"competitions": [{"status": {"type": {"state": "in"}}}]}
    }
    requests = mock_slate(collector, monkeypatch, events, summaries)
    games, rows, _ = collector.collect(DAY)
    assert [(game[0], game[1]) for game in games] == [("future", "CHI @ IND")]
    assert {row.espn_event_id for row in rows} == {"future"}
    assert all(row.is_pregame for row in rows)
    assert "summary?event=live" not in requests
    assert "summary?event=final" not in requests
    assert "summary?event=past-tip" not in requests

    _, rows, _ = collector.collect(DAY, include_started=True)
    assert {row.espn_event_id for row in rows if not row.is_pregame} == {
        "live", "final", "past-tip", "started-during-fetch",
    }


@pytest.mark.parametrize("blocked", [True, False], ids=["403", "timeout"])
def test_cdn_failure_does_not_stop_espn_or_write_in_dry_run(collector, monkeypatch, tmp_path, capsys, blocked):
    mock_slate(collector, monkeypatch, [event("future")], {"summary?event=future": {}})
    espn = collector.fetch_json

    def fetch(url, *, timeout=None):
        if url.startswith(collector.NBA_CDN):
            assert timeout == 3
            if blocked:
                raise HTTPError(url, 403, "Forbidden", None, None)
            raise TimeoutError("timed out")
        return espn(url)

    monkeypatch.setattr(collector, "fetch_json", fetch)
    archive = tmp_path / "lineups.sqlite"
    assert collector.main(["--archive", str(archive), "--probe-nba-cdn", "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "Games captured: **1**" in output
    assert "ESPN: reachable" in output
    assert "NBA CDN: probe unavailable" in output
    assert not archive.exists()


def test_cdn_reports_starter_flags_for_pretip_game(collector, monkeypatch):
    def fetch(url, *, timeout):
        if "/scoreboard/" in url:
            return {"scoreboard": {"gameDate": str(DAY), "games": [{
                "gameId": "002", "gameStatus": 1, "gameTimeUTC": (NOW + timedelta(hours=1)).isoformat(),
            }]}}
        assert url.endswith("/boxscore/boxscore_002.json")
        return {"game": {
            "gameStatus": 1,
            "awayTeam": {"players": [{"starter": "1"}, {"starter": "0"}]},
            "homeTeam": {"players": [{"starter": 1}, {"starter": True}]},
        }}

    monkeypatch.setattr(collector, "fetch_json", fetch)
    assert collector.probe_nba_cdn(DAY) == "reachable (pre-tip starter flags: 1 away, 2 home)"


def test_archive_appends_idempotently_by_capture_minute(collector, monkeypatch, tmp_path):
    mock_slate(collector, monkeypatch, [event("future")], {"summary?event=future": {}})
    _, rows, _ = collector.collect(DAY)
    archive = tmp_path / "lineups.sqlite"
    assert collector.append_snapshots(archive, []) == 0
    assert not archive.exists()
    assert collector.append_snapshots(archive, rows) == len(rows)
    assert collector.append_snapshots(archive, rows) == 0
    assert collector.append_snapshots(archive, [replace(rows[0], captured_at_utc=(NOW + timedelta(seconds=20)).isoformat())]) == 0

    later = (NOW + timedelta(minutes=1)).isoformat()
    assert collector.append_snapshots(archive, [replace(rows[0], captured_at_utc=later, captured_at_bucket=later)]) == 1
    with sqlite3.connect(archive) as connection:
        written = connection.execute(
            "SELECT captured_at_utc, slate_date_et, is_pregame, source FROM snapshots WHERE espn_athlete_id = ? ORDER BY captured_at_utc",
            (rows[0].espn_athlete_id,),
        ).fetchall()
    assert written == [(NOW.isoformat(), str(DAY), 1, "ESPN"), (later, str(DAY), 1, "ESPN")]


def test_official_nba_flags_fall_back_to_exact_espn_roster_identity(collector, monkeypatch, tmp_path):
    tip = NOW + timedelta(hours=1)
    fixture = event("future", tipoff=tip)
    fixture["season"] = {"type": {"id": "2"}}
    mock_slate(collector, monkeypatch, [fixture], {
        "summary?event=future": {},
        "teams/1/depthcharts": {},
        "teams/1/roster": {"athletes": [athlete(1, "Luka Dončić"), athlete(2, "Possibly Out"),
                                       athlete(3, "Unknown Role"), athlete(4, "Duplicate Name"),
                                       athlete(5, "Duplicate Name")]},
        "teams/1/injuries": {"injuries": [{"athlete": athlete(2, "Possibly Out"), "status": "Out"}]},
    })
    espn = collector.fetch_json

    def fetch(url, *, timeout=None):
        if not url.startswith(collector.NBA_CDN):
            return espn(url)
        assert timeout == 3
        if "/scoreboard/" in url:
            return {"scoreboard": {"gameDate": str(DAY), "games": [{
                "gameId": "002", "gameStatus": 1, "gameTimeUTC": tip.isoformat(),
                "homeTeam": {"teamTricode": "IND"}, "awayTeam": {"teamTricode": "CHI"},
            }]}}
        return {"game": {"gameStatus": 1, "homeTeam": {"players": [
            {"name": "Luka Doncic", "starter": "1"}, {"name": "Duplicate Name", "starter": "1"},
            {"name": "Possibly Out", "starter": "1"},
        ]}, "awayTeam": {"players": []}}}

    monkeypatch.setattr(collector, "fetch_json", fetch)
    archive = tmp_path / "lineups.sqlite"
    assert collector.main(["--archive", str(archive), "--use-nba-cdn", "--capture-id", "100/1"]) == 0
    with sqlite3.connect(archive) as conn:
        rows = conn.execute("""
            SELECT espn_athlete_id, injury_status, expected_role, role_confidence, source
            FROM snapshots WHERE team_abbr = 'IND' ORDER BY espn_athlete_id
        """).fetchall()
        assert rows == [
            ("1", "ACTIVE", "starter", "confirmed_nba_cdn", "ESPN+NBA CDN"),
            ("2", "OUT", "out", "injury_only", "ESPN+NBA CDN"),
            ("3", "UNKNOWN", "unknown", "injury_only", "ESPN+NBA CDN"),
            ("4", "UNKNOWN", "unknown", "injury_only", "ESPN+NBA CDN"),
            ("5", "UNKNOWN", "unknown", "injury_only", "ESPN+NBA CDN"),
        ]
        assert conn.execute("SELECT * FROM pregame_capture_schedule").fetchone() == (
            "100/1", "future", str(DAY), NOW.isoformat(), tip.isoformat(), "IND", "CHI",
        )


def test_injury_feed_without_depth_chart_does_not_invent_roles(collector):
    players = list(collector.team_players("1", {}, {}, {"injuries": [
        {"athlete": athlete(1), "status": "Questionable"},
        {"athlete": athlete(2), "status": "Out"},
    ]}, {}, True, roster=[athlete(3)]))
    assert {row[0]: (row[2], row[4]) for row in players} == {
        "1": ("QUESTIONABLE", "unknown"), "2": ("OUT", "out"), "3": ("UNKNOWN", "unknown"),
    }
