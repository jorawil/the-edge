import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from betting_model.forecast_archive import pending_forecasts

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "generate_pregame_forecasts.py"
_SPEC = importlib.util.spec_from_file_location("generate_pregame_forecasts", _SCRIPT)
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)


def test_generate_creates_future_forecasts_from_roster_and_prior_games(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    event_start = now + timedelta(days=2)
    games = {}
    for index in range(3):
        when = now - timedelta(days=3 - index)
        games[f"prior-{index}"] = {
            "date_utc": when.isoformat(),
            "season_type_id": 2,
            "players": [{
                "athlete_id": "123", "player": "Example Player",
                "category": "", "dnp": False,
                "stats": {
                    "points": str(20 + index),
                    "rebounds": "5",
                    "assists": "4",
                    "minutes": "30:00",
                    "threePointFieldGoalsMade-threePointFieldGoalsAttempted": "2-5",
                },
            }],
        }
    data_path = tmp_path / "data" / "nba" / "games.json"
    data_path.parent.mkdir(parents=True)
    data_path.write_text(json.dumps({
        "updated": (now - timedelta(minutes=5)).isoformat(),
        "games": games,
    }), encoding="utf-8")

    event = {
        "event_id": "future-game",
        "event_start": event_start.isoformat(),
        "home_team_id": "100", "away_team_id": "200",
        "home_team": "HOM", "away_team": "AWY",
        "home_team_name": "Home City Team", "away_team_name": "Away City Team",
    }
    second_event = {**event, "event_id": "future-game-2",
                    "event_start": (event_start + timedelta(days=1)).isoformat()}
    monkeypatch.setattr(_MODULE, "upcoming_events", lambda *args, **kwargs: ([event, second_event], []))
    monkeypatch.setattr(
        _MODULE, "team_roster",
        lambda sport, team_id: ([{
            "player_id": "123", "player_name": "Example Player",
            "position": "G", "roster_status": "Active",
        }] if team_id == "100" else []),
    )

    index_calls = []
    original_index = _MODULE.build_history_index
    def tracked_index(*args, **kwargs):
        index_calls.append(kwargs["sport"])
        return original_index(*args, **kwargs)
    monkeypatch.setattr(_MODULE, "build_history_index", tracked_index)

    archive_path = tmp_path / "forecasts.sqlite"
    report = _MODULE.generate(
        "nba", data_root=tmp_path / "data", archive_path=archive_path, days=7,
    )

    assert report["ok"] is True
    assert report["forecasts_archived"] == 10
    assert report["forecast_rows"] == 10
    assert len(report["forecasts"]) == 10
    assert {row["market"] for row in report["forecasts"]} == {"PTS", "REB", "AST", "3PM", "PRA"}
    assert all(row["calibrated"] is False for row in report["forecasts"])
    assert all(row["projected_value"] is not None for row in report["forecasts"])
    pts = next(row for row in report["forecasts"] if row["market"] == "PTS")
    assert pts["opportunity_window_games"] == 5
    assert pts["efficiency_window_games"] == 20
    assert pts["n_efficiency_history"] == 3
    assert pts["n_opportunity"] == 3
    assert ":o5:e20:k5:" in pts["model_version"]
    assert all(row["home_team_name"] == "Home City Team" for row in report["forecasts"])
    assert all(row["away_team_name"] == "Away City Team" for row in report["forecasts"])
    assert all(row["warnings"] for row in report["forecasts"])
    assert index_calls == ["nba"]
    assert report["odds_api_calls"] == 0
    assert report["calibration_claimed"] is False
    assert report["archive_storage_format"].startswith("gzip-compressed")
    assert report["archive_summary"]["snapshots"] == 10
    assert report["archive_summary"]["results"] == 0
    assert report["archive_summary"]["size_bytes"] > 0
    assert report["history_index"]["eligible_events"] == 3
    assert report["history_index"]["player_market_histories"] == 5
    assert report["history_index"]["projection_input_at"] == (now - timedelta(minutes=5)).isoformat()
    saved = pending_forecasts(archive_path)
    assert len(saved) == 10
    assert {row["market"] for row in saved} == {"PTS", "REB", "AST", "3PM", "PRA"}
    assert all(row["projection_input_at"] == (now - timedelta(minutes=5)).isoformat()
               for row in saved)
    assert all(_MODULE._aware_time(row["projection_at"]) < event_start for row in saved)
    assert all(_MODULE._aware_time(row["projection_at"]) >= now for row in saved)



def test_roster_parser_handles_nested_position_groups():
    found = {}
    _MODULE._walk_roster({
        "athletes": [{
            "position": "Guard",
            "items": [{
                "id": "123", "fullName": "Example Player",
                "position": {"abbreviation": "G"},
            }],
        }],
    }, found)
    assert found["123"]["player_name"] == "Example Player"
    assert found["123"]["position"] == "G"


def test_upcoming_events_filters_non_regular_and_past_games(monkeypatch):
    from datetime import date

    future = datetime.now(timezone.utc) + timedelta(days=1)
    payload = {
        "events": [{
            "id": "future-regular",
            "date": future.isoformat(),
            "season": {"type": {"id": "2"}},
            "competitions": [{
                "competitors": [
                    {"homeAway": "home", "team": {"id": "100", "abbreviation": "HOM"}},
                    {"homeAway": "away", "team": {"id": "200", "abbreviation": "AWY"}},
                ],
            }],
        }, {
            "id": "future-postseason",
            "date": future.isoformat(),
            "season": {"type": 3},
            "competitions": [{
                "competitors": [
                    {"homeAway": "home", "team": {"id": "100", "abbreviation": "HOM"}},
                    {"homeAway": "away", "team": {"id": "200", "abbreviation": "AWY"}},
                ],
            }],
        }],
    }
    monkeypatch.setattr(_MODULE, "fetch_json", lambda url: payload)
    events, errors = _MODULE.upcoming_events("nba", start_day=date.today(), days=1)
    assert errors == []
    assert [event["event_id"] for event in events] == ["future-regular"]



def test_fetch_json_does_not_retry_permanent_http_errors(monkeypatch):
    calls = []

    def fail(url_request, timeout):
        calls.append(url_request.full_url)
        raise _MODULE.urllib.error.HTTPError(
            url_request.full_url, 404, "Not Found", hdrs=None, fp=None,
        )

    monkeypatch.setattr(_MODULE.urllib.request, "urlopen", fail)
    with pytest.raises(RuntimeError, match="non-retryable HTTP 404"):
        _MODULE.fetch_json("https://example.invalid/roster")
    assert len(calls) == 1



def test_generate_does_not_archive_if_kickoff_passes_during_projection(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    event_start = now + timedelta(days=2)
    games = {}
    for index in range(3):
        when = now - timedelta(days=3 - index)
        games[f"prior-{index}"] = {
            "date_utc": when.isoformat(), "season_type_id": 2,
            "players": [{
                "athlete_id": "123", "player": "Example Player",
                "category": "", "dnp": False,
                "stats": {
                    "points": str(20 + index), "rebounds": "5",
                    "assists": "4", "minutes": "30:00",
                    "threePointFieldGoalsMade-threePointFieldGoalsAttempted": "2-5",
                },
            }],
        }
    data_path = tmp_path / "data" / "nba" / "games.json"
    data_path.parent.mkdir(parents=True)
    data_path.write_text(json.dumps({
        "updated": (now - timedelta(minutes=5)).isoformat(), "games": games,
    }), encoding="utf-8")
    event = {
        "event_id": "racing-game", "event_start": event_start.isoformat(),
        "home_team_id": "100", "away_team_id": "200",
        "home_team": "HOM", "away_team": "AWY",
    }
    monkeypatch.setattr(_MODULE, "upcoming_events", lambda *args, **kwargs: ([event], []))
    monkeypatch.setattr(_MODULE, "team_roster", lambda sport, team_id: ([{
        "player_id": "123", "player_name": "Example Player",
        "position": "G", "roster_status": "Active",
    }] if team_id == "100" else []))
    calls = []
    def advancing_clock():
        calls.append(None)
        return now if len(calls) == 1 else event_start + timedelta(seconds=1)
    monkeypatch.setattr(_MODULE, "_utc_now", advancing_clock)

    archive_path = tmp_path / "forecasts.sqlite"
    report = _MODULE.generate(
        "nba", data_root=tmp_path / "data", archive_path=archive_path, days=1,
    )
    assert report["forecasts_archived"] == 0
    assert report["skipped"]["event_started_during_projection"] == 5
    assert report["archive_summary"]["snapshots"] == 0


def test_nfl_generator_archives_reconciled_backup_qb_and_role_recency(tmp_path, monkeypatch):
    from zoneinfo import ZoneInfo

    now = datetime.now(timezone.utc)
    day = now.astimezone(ZoneInfo("America/New_York")).date()
    # Force the fixture's event into the same ET slate as its as-of timestamp,
    # including when CI runs late in the ET day. Production archive clock
    # remains real and forecast must be strictly pre-start.
    start = now + timedelta(minutes=5)
    if start.astimezone(ZoneInfo("America/New_York")).date() != day:
        day = start.astimezone(ZoneInfo("America/New_York")).date()

    def row(pid, category, stats):
        return {"athlete_id": pid, "team": "KC", "category": category, "dnp": False, "stats": stats}

    games = {}
    for index, carries in enumerate((22, 23, 17, 1, 1)):
        players = [row("starter", "passing", {"passingYards": 280, "completions/passingAttempts": "20/30"}),
                   row("backup", "passing", {"passingYards": 130, "completions/passingAttempts": "12/20"}),
                   row("lead", "rushing", {"rushingYards": 70, "rushingAttempts": 15}),
                   row("reserve", "rushing", {"rushingYards": -2 if index == 3 else carries*4,
                                               "rushingAttempts": carries})]
        for pid in ("receiver1", "receiver2", "receiver3"):
            players.append(row(pid, "receiving", {"receivingYards": 65, "receivingTargets": 6, "receptions": 4}))
        games[str(index)] = {"date_utc": (now - timedelta(days=5-index)).isoformat(),
                             "season_type_id": 2, "players": players}
    data = tmp_path / "data" / "nfl" / "games.json"
    data.parent.mkdir(parents=True)
    data.write_text(json.dumps({"games": games, "updated": (now - timedelta(minutes=1)).isoformat()}))
    event = {"event_id": "future-nfl", "event_start": start.isoformat(),
             "home_team_id": "100", "away_team_id": "200", "home_team": "KC", "away_team": "NE"}
    monkeypatch.setattr(_MODULE, "upcoming_events", lambda *args, **kwargs: ([event], []))
    roles = {"starter": ("QB", 0, "OUT"), "backup": ("QB", 1, "Questionable"),
             "lead": ("RB", 0, ""), "reserve": ("RB", 1, ""),
             "receiver1": ("WR", 0, ""), "receiver2": ("WR", 1, "Questionable"),
             "receiver3": ("TE", 0, "")}
    monkeypatch.setattr(_MODULE, "nfl_depth_chart", lambda team: roles if team == "KC" else {})
    monkeypatch.setattr(_MODULE, "team_roster", lambda sport, team_id: [
        {"player_id": pid, "position": role, "player_name": pid, "roster_status": "Active"}
        for pid, (role, _, _) in roles.items()] if team_id == "100" else [])
    archive = tmp_path / "forecasts.sqlite"
    report = _MODULE.generate("nfl", data_root=tmp_path / "data", archive_path=archive,
                              nfl_slate_date=day)
    assert report["forecasts_archived"] > 0
    saved = pending_forecasts(archive)
    values = {(r["player_id"], r["market"]): r["projected_value"] for r in saved}
    assert ("starter", "PASS_YDS") not in values
    assert values["reserve", "RUSH_YDS"] < values["lead", "RUSH_YDS"]
    assert ("receiver2", "REC_YDS") in values  # questionable is not excluded
    assert sum(value for (pid, market), value in values.items() if market == "REC_YDS") == pytest.approx(
        values["backup", "PASS_YDS"])
    assert len({r["projection_at"] for r in saved}) == 1
    assert all(r["model_version"].startswith("opportunity-rate-v2:nfl:") for r in saved)
    # A same-day explicit exclusion overrides a questionable depth status.
    if day == now.astimezone(ZoneInfo("America/New_York")).date():
        inactive = tmp_path / "forecasts" / "nfl_pregame_inactives.json"
        inactive.parent.mkdir()
        inactive.write_text(json.dumps({"slate_date_et": day.isoformat(), "events": {
            event["event_id"]: {"KC": ["receiver2"]}
        }}))
        second = _MODULE.generate("nfl", data_root=tmp_path / "data", archive_path=archive,
                                  nfl_slate_date=day)
        assert all(r["player_id"] != "receiver2" for r in second["forecasts"])
        assert len(pending_forecasts(archive)) > len(saved)  # immutable prior revision retained


def test_nfl_generator_filters_low_attempt_passing_games_before_both_windows(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    start = now + timedelta(days=1)

    def passing(pid, attempts, yards):
        return {
            "athlete_id": pid, "team": "KC", "category": "passing", "dnp": False,
            "stats": {"passingYards": yards, "completions/passingAttempts": f"{attempts // 2}/{attempts}"},
        }

    # 21 qualifying starts followed by four cameos. The 15-attempt threshold
    # is inclusive and the most recent four appearances
    # must not consume any slots in the 20-game rolling windows.
    attempts = [30] * 20 + [15] + [14, 7, 3, 0]
    games = {}
    for idx, att in enumerate(attempts):
        players = [passing("qb", att, 6 * att if att >= 15 else 0)]
        # This QB has enough appearances overall but just two qualifying ones;
        # no passing forecast may be fabricated by falling back to cameos.
        players.append(passing("cameo_qb", 15 if idx < 2 else 1, 90 if idx < 2 else 0))
        players.append({
            "athlete_id": "cameo_qb", "team": "KC", "category": "rushing", "dnp": False,
            "stats": {"rushingYards": 6, "rushingAttempts": 2},
        })
        games[str(idx)] = {
            "date_utc": (now - timedelta(days=len(attempts) - idx)).isoformat(),
            "season_type_id": 2,
            "players": players,
        }
    data = tmp_path / "data" / "nfl" / "games.json"
    data.parent.mkdir(parents=True)
    data.write_text(json.dumps({"games": games, "updated": (now - timedelta(minutes=1)).isoformat()}))
    event = {
        "event_id": "future-nfl", "event_start": start.isoformat(),
        "home_team_id": "100", "away_team_id": "200", "home_team": "KC", "away_team": "NE",
    }
    roles = {"qb": ("QB", 0, ""), "cameo_qb": ("QB", 1, "")}
    monkeypatch.setattr(_MODULE, "upcoming_events", lambda *args, **kwargs: ([event], []))
    monkeypatch.setattr(_MODULE, "nfl_depth_chart", lambda team: roles if team == "KC" else {})
    monkeypatch.setattr(_MODULE, "team_roster", lambda sport, team_id: [
        {"player_id": pid, "position": "QB", "player_name": pid, "roster_status": "Active"}
        for pid in roles] if team_id == "100" else [])

    archive = tmp_path / "forecasts.sqlite"
    report = _MODULE.generate("nfl", data_root=tmp_path / "data", archive_path=archive, days=1)
    rows = {(r["player_id"], r["market"]): r for r in report["forecasts"]}
    qb = rows["qb", "PASS_YDS"]
    full_attempts = 19 * 30 + 15
    league_prior = (20 * 30 * 6 + 15 * 6 + 180) / (sum(attempts) + 30 + len(attempts) - 2)
    expected_efficiency = (6 * full_attempts + 20 * league_prior) / (full_attempts + 20)
    assert qb["n_history"] == qb["n_efficiency_history"] == qb["n_opportunity"] == 20
    assert qb["projected_opportunity"] == pytest.approx(full_attempts / 20)
    assert qb["projected_efficiency"] == pytest.approx(expected_efficiency)
    assert qb["projected_value"] == pytest.approx(full_attempts / 20 * expected_efficiency)
    assert ("cameo_qb", "PASS_YDS") not in rows
    assert rows["cameo_qb", "RUSH_YDS"]["projected_opportunity"] == pytest.approx(2)
    assert any("at least 15 pass attempts" in warning for warning in qb["warnings"])
    saved = {(r["player_id"], r["market"]): r for r in pending_forecasts(archive)}
    assert saved["qb", "PASS_YDS"]["projected_value"] == pytest.approx(qb["projected_value"])
    assert ("cameo_qb", "PASS_YDS") not in saved
