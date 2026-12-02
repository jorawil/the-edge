import gzip
import importlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from betting_model import forecast_archive
from betting_model.opportunity_rate_v3 import PREGAME_MODEL_VERSION, project_opportunity_rate_v3

TIP = datetime(2026, 12, 2, 3, tzinfo=timezone.utc)
NOW = TIP - timedelta(hours=1)
DAY = (TIP - timedelta(hours=5)).date()


@pytest.fixture
def modules(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    return [
        importlib.import_module(f"scripts.{name}")
        for name in ("run_opportunity_rate_v3_pregame_shadow", "run_opportunity_rate_v3_shadow",
                     "collect_nba_pregame_lineups", "diagnose_opportunity_rate_v3_shadow")
    ]


def player(pid, starter, minutes, points):
    return {"athlete_id": pid, "starter": starter, "stats": {
        "minutes": minutes, "points": points, "rebounds": 4, "assists": 3,
        "threePointFieldGoalsMade-threePointFieldGoalsAttempted": "1-4",
    }}


def game(when, players):
    return {"date_utc": when.isoformat(), "retrieved_at": (when + timedelta(hours=2)).isoformat(),
            "season_type_id": 2, "status": "Final", "source": "ESPN", "players": players}


def season():
    return {
        str(day): game(TIP - timedelta(days=day), [
            player("1", False, 16, 8), player("2", True, 32, 23),
            *(player(f"p{i}", True, 30, 20 + i) for i in range(20)),
        ]) for day in range(1, 8)
    }


def project(market="PTS", games=None, history=None, **override):
    if history is None:
        history = [
            {"actual": 8, "opportunity": 16, "event_time": (TIP - timedelta(days=d)).isoformat()}
            for d in (5, 4, 3, 2, 1)
        ]
    return project_opportunity_rate_v3(
        market, history, history[-5:], games=season() if games is None else games,
        player_id="1", before_event_time=TIP.isoformat(), pooled_prior_efficiency=0.5,
        shrinkage_strength=10, **override,
    )


@pytest.mark.parametrize("market", ["PTS", "REB", "AST", "PRA", "3PM"])
def test_none_preserves_exact_output(market):
    before = project(market)
    after = project(market, pregame_expected_role=None, pregame_injury_status=None, role_confidence=None)
    assert json.dumps(after) == json.dumps(before)
    assert "is_role_flip" not in before["role_metadata"]


@pytest.mark.parametrize("override", [{"pregame_expected_role": "out"}, {"pregame_injury_status": "OUT"}])
def test_out_has_no_active_forecast(override):
    for market in ("PTS", "3PM"):
        result = project(market, **override)
        assert result["availability_status"] == "OUT"
        assert not result["ok"]
        assert "projected_value" not in result


def test_role_flip_weights_prior_and_personal_minutes():
    games = season()
    for i in (8, 9, 10):
        games[str(i)] = game(TIP - timedelta(days=i), [player("1", True, 36, 25)])
    normal = project(games=games, pregame_expected_role="bench")
    projected = project(games=games, pregame_expected_role="starter", role_confidence="projected_depth_chart")
    confirmed = project(games=games, pregame_expected_role="starter", role_confidence="confirmed_pregame")
    assert normal["projected_opportunity"] == 16
    assert projected["projected_opportunity"] == 26
    assert confirmed["projected_opportunity"] == 31
    assert projected["role_metadata"]["is_role_flip"]
    assert confirmed["role_metadata"]["prior_source"] == "starter_prior"
    assert confirmed["prior_efficiency"] > normal["prior_efficiency"]
    assert confirmed["projected_value"] > projected["projected_value"] > normal["projected_value"]


def test_established_starter_minutes_and_no_same_date_leakage():
    games = season()
    for sample in games.values():
        sample["players"][0]["starter"] = True
    starter = project(games=games, pregame_expected_role="starter", role_confidence="confirmed_pregame")
    assert starter["projected_opportunity"] == project(games=games)["projected_opportunity"] == 16
    assert not starter["role_metadata"]["is_role_flip"]
    demotion = project(games=games, pregame_expected_role="bench")
    assert demotion["role_metadata"]["is_role_flip"]
    assert demotion["projected_opportunity"] == 16  # No point-in-time bench baseline.
    clean = project(pregame_expected_role="starter", role_confidence="projected_depth_chart")
    assert clean["role_metadata"]["minutes_source"] == "league_target_role"
    history = [
        {"actual": 8, "opportunity": 16, "event_time": (TIP - timedelta(days=d)).isoformat()}
        for d in (5, 4, 3, 2, 1)
    ]
    games = season()
    for i, when in enumerate((TIP - timedelta(hours=1), TIP - timedelta(hours=4))):
        games[f"leaky-{i}"] = game(when, [player("1", True, 99, 99)])
        history.insert(0, {"actual": 99, "opportunity": 99, "event_time": when.isoformat()})
    assert project(games=games, history=history, pregame_expected_role="starter",
                   role_confidence="projected_depth_chart") == clean


def test_evening_revisions_grade_and_compare_without_overwriting_morning(tmp_path, modules, monkeypatch):
    runner, morning, collector, diagnostic = modules
    now = NOW
    monkeypatch.setattr(runner, "_utc_now", lambda: now)
    monkeypatch.setattr(forecast_archive, "_now", lambda: now)
    monkeypatch.setattr(runner, "_scheduled_events", lambda _: [("event", TIP, {"IND", "CHI"})])
    games_path = tmp_path / "nba" / "games.json"
    games_path.parent.mkdir()
    games = season()
    games_path.write_text(json.dumps({"games": games, "updated": (now - timedelta(minutes=30)).isoformat()}))
    archive, live, lineups = [tmp_path / f"{name}.sqlite" for name in ("shadow", "live", "lineups")]

    def snapshot(pid, path, version):
        return forecast_archive.archive_forecast({
            "sport": "nba", "event_id": "event", "event_start": TIP.isoformat(),
            "player_id": pid, "market": "PTS", "n_history": 7, "n_opportunity": 5,
            "projected_value": 8, "projected_opportunity": 16, "source": "test",
            "model_version": version, "projection_at": now.isoformat(),
        }, path)

    # Exercise migration from the pre-Phase-2 unique index.
    assert snapshot("1", archive, morning.MODEL_VERSION)["ok"]
    assert snapshot("1", live, "opportunity-rate-v2")["ok"]
    with sqlite3.connect(archive) as conn:
        conn.execute("CREATE UNIQUE INDEX v3_shadow_daily_key "
                     "ON forecast_snapshots (date(event_start), event_id, player_id, market)")

    def lineup(captured, injury):
        return [collector.SnapshotRow(
            captured.isoformat(), DAY.isoformat(), "event", TIP.isoformat(), team, pid, name,
            status, "", role, "confirmed_pregame", "ESPN", True, captured.isoformat(),
        ) for team, pid, name, status, role in (
            ("IND", "1", "Spot Starter", "ACTIVE", "starter"),
            ("CHI", "2", "Veteran", injury, "starter"),
        )]

    collector.append_snapshots(lineups, lineup(now, "ACTIVE"))
    assert runner.generate(tmp_path, archive, lineups, DAY)[0][1] == 10
    assert runner.generate(tmp_path, archive, lineups, DAY) == []
    now += timedelta(minutes=20)
    collector.append_snapshots(lineups, lineup(now, "OUT"))
    assert runner.generate(tmp_path, archive, lineups, DAY)[0][1:] == (
        5, ["Spot Starter (bench → starter)"], ["Veteran"],
    )
    assert morning._save_snapshots(archive, [{
        "event_id": "event", "event_start": TIP.isoformat(), "player_id": "1", "market": "PTS",
    }])["duplicates"] == 1

    packed = gzip.compress(archive.read_bytes())
    archive.write_bytes(gzip.decompress(packed))
    with sqlite3.connect(archive) as conn:
        assert dict(conn.execute("SELECT model_version, COUNT(*) FROM forecast_snapshots GROUP BY 1")) == {
            morning.MODEL_VERSION: 1, PREGAME_MODEL_VERSION: 15,
        }
        assert conn.execute("""
            SELECT COUNT(*) FROM forecast_snapshots WHERE player_id = '2'
            AND json_extract(payload_json, '$.lineup_captured_at') = ?
        """, (now.isoformat(),)).fetchone()[0] == 0
    now = TIP + timedelta(hours=3)
    assert runner.generate(tmp_path, archive, lineups, DAY) == []
    games["event"] = game(TIP, [player("1", True, 32, 24), player("2", True, 30, 20)])
    games_path.write_text(json.dumps({"games": games}))

    grade_module = importlib.import_module("scripts.grade_forecast_archive")

    class Clock(datetime):
        @classmethod
        def now(cls, _tz):
            return now

    monkeypatch.setattr(grade_module, "datetime", Clock)
    assert runner.grade(archive, tmp_path)["graded"] == 16
    assert runner.grade(live, tmp_path)["graded"] == 1
    report = diagnostic.render(live, archive, games_path)
    assert "Three-way comparison" in report
    assert "OUT exclusions in latest lineup revisions:** 1" in report
    assert "### Role Flip" in report and "### Spot Starter" in report
    assert "16.00 → 16.00 → 5.43 (1)" in report
