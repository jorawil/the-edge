from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from betting_model import forecast_archive
from betting_model.opportunity_rate_v3 import EASTERN, PREGAME_MODEL_VERSION
from betting_model.opportunity_rate_v4 import (
    MODEL_VERSION, PriorContext, adjusted_values, allowance_multiplier, dampening_factor,
)
from scripts import grade_forecast_archive, run_opportunity_rate_v4_shadow as runner
from scripts.collect_nba_pregame_lineups import SnapshotRow, append_snapshots

NOW = datetime(2026, 12, 6, 20, tzinfo=timezone.utc)
START = NOW + timedelta(hours=2)


def _box(team, player, *, fga=10, ast=4, dnp=False):
    return {
        "team": team, "athlete_id": player, "category": "", "dnp": dnp,
        "stats": {"minutes": "30:00", "fieldGoalsMade-fieldGoalsAttempted": f"4-{fga}",
                  "freeThrowsMade-freeThrowsAttempted": "1-2", "turnovers": "2", "assists": ast},
    }


def _game(when, *, home="AAA", away="BBB", away_score=120, away_reb=45, away_ast=25,
          players=(), retrieved=None, season=2027):
    return {
        "date_utc": when.isoformat(),
        "retrieved_at": (retrieved or when + timedelta(hours=3)).isoformat(),
        "season_year": season, "season_type_id": 2, "status": "Final",
        "scores": {home: 105, away: away_score},
        "team_stats": [
            {"team": home, "stats": {"totalRebounds": "40", "assists": "22"}},
            {"team": away, "stats": {"totalRebounds": away_reb, "assists": away_ast}},
        ],
        "players": list(players),
    }


def _lineup(team, player, *, status="ACTIVE"):
    return {"team_abbr": team, "espn_athlete_id": player, "injury_status": status,
            "expected_role": "starter"}


def test_matchup_clamps_and_uses_only_observed_same_season_prior_box_scores():
    clubs = [f"T{i}" for i in range(12)]
    games = {}
    for i in range(0, len(clubs), 2):
        for j in range(6):
            games[f"{i}-{j}"] = _game(
                NOW - timedelta(days=j + 2), home=clubs[i], away=clubs[i + 1],
                away_score=160 if i == 0 else 110,
                away_reb=70 if i == 0 else 42, away_ast=10 if i == 0 else 22,
            )
    for k in range(22):
        games[f"wrong-season-{k}"] = _game(NOW - timedelta(days=2), home="T0",
                                             away="T1", season=2026, away_score=10)
        games[f"now-{k}"] = _game(NOW - timedelta(hours=5), home="T0",
                                    away="T1", away_score=10)
        games[f"not-yet-observed-{k}"] = _game(
            NOW - timedelta(days=1), home="T0", away="T1", away_score=10,
            retrieved=NOW + timedelta(minutes=10),
        )
    context = PriorContext(games, START, NOW)
    assert context.matchup("T0") == {"PTS": 1.10, "REB": 1.10, "AST": 0.90}
    assert context.matchup("missing") == {"PTS": 1.0, "REB": 1.0, "AST": 1.0}
    assert allowance_multiplier(0, 20) == 0.90
    assert allowance_multiplier(22, 20) == 1.10
    assert allowance_multiplier(21, 20) == 1.05
    assert allowance_multiplier(None, 0) == 1.0


def test_active_high_usage_return_dampens_halves_and_preserves_rebounds():
    games = {}
    for offset in range(13, 0, -1):
        absent = offset <= 3
        players = [_box("AAA", "player", fga=12 if offset <= 5 else 10, ast=5 if offset <= 5 else 4)]
        players += [_box("AAA", str(i), fga=6, ast=2) for i in range(7)]
        players += [_box("AAA", "star", fga=24, ast=9, dnp=absent)]
        games[str(offset)] = _game(NOW - timedelta(days=offset), players=players)
    context = PriorContext(games, START, NOW)
    entries = [_lineup("AAA", "player"), _lineup("AAA", "star"), _lineup("BBB", "other")]
    returning = context.returning_stars("AAA", entries)
    assert returning == ["star"]
    factors, star = context.costar("AAA", "player", returning)
    expected_pts_factor = ((10 + .44 * 2 + 2) + (12 + .44 * 2 + 2)) / (2 * (12 + .44 * 2 + 2))
    assert factors == pytest.approx({"AST": 0.90, "PTS": expected_pts_factor})
    assert star == "star"
    assert context.returning_stars("AAA", [entries[0], _lineup("AAA", "star", status="QUESTIONABLE")]) == []
    assert context.costar("AAA", "star", returning) == ({}, None)
    games["1"]["players"][-1]["dnp"] = False
    assert PriorContext(games, START, NOW).returning_stars("AAA", entries) == []
    assert dampening_factor(7, 6.3) == pytest.approx(.95)
    assert dampening_factor(5, 8) == 1.0
    assert dampening_factor(9, 1) == 0.90
    base = {"PTS": 20, "REB": 10, "AST": 5, "PRA": 34}
    adjusted = adjusted_values(base, {"REB": 1.05}, {"PTS": .95, "AST": .9})
    assert adjusted == pytest.approx({"PTS": 19, "REB": 10.5, "AST": 4.5, "PRA": 33})
    assert adjusted_values({"PTS": 20, "PRA": 30}, {}, {"PTS": .90})["PRA"] == 30


def _add_lineup(path, capture, day, *, status="ACTIVE"):
    append_snapshots(path, [
        SnapshotRow(capture.isoformat(), day.isoformat(), "1", START.isoformat(), team,
                    pid, pid, status if team == "AAA" else "ACTIVE", "", "starter",
                    "confirmed_pregame", "ESPN", True, capture.isoformat())
        for team, pid in (("AAA", "a"), ("BBB", "b"))
    ])


def _add_parent(path, capture, version=PREGAME_MODEL_VERSION):
    ids = {}
    for market, value in (("PTS", 20), ("REB", 9), ("AST", 5), ("PRA", 33), ("3PM", 2)):
        result = forecast_archive.archive_forecast({
            "sport": "nba", "event_id": "1", "event_start": START.isoformat(), "player_id": "a",
            "player_name": "A", "team": "AAA", "opponent": "BBB", "market": market,
            "projected_value": value, "projected_opportunity": 30, "model_version": version,
            "projection_at": (capture + timedelta(minutes=1)).isoformat(),
            "source": "fixture v3", "n_history": 5, "n_opportunity": 5,
            "lineup_captured_at": capture.isoformat(),
        }, path)
        assert result["ok"]
        ids[market] = result["snapshot_id"]
    return ids


def test_cli_uses_only_exact_newest_v3_pregame_revision_and_grades_v4_separately(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(forecast_archive, "_now", lambda: NOW)
    monkeypatch.setattr(runner, "_utc_now", lambda: NOW)
    data, v3, v4, lineups = (tmp_path / name for name in ("data", "v3.sqlite", "v4.sqlite", "lineups.sqlite"))
    day = START.astimezone(EASTERN).date()
    (data / "nba").mkdir(parents=True)
    (data / "nba" / "games.json").write_text('{"games": {}}')
    old = NOW - timedelta(minutes=30)
    latest = NOW - timedelta(minutes=15)
    for capture in (old, latest):
        _add_lineup(lineups, capture, day)
    _add_parent(v3, old)
    _add_parent(v3, latest, "opportunity-rate-v3")
    argv = ["--data-root", str(data), "--archive", str(v4), "--v3-archive", str(v3),
            "--lineups", str(lineups), "--date", day.isoformat()]
    assert runner.main(argv) == 0
    assert not v4.exists()  # no newer v3-pregame revision; no stale pairing
    ids = _add_parent(v3, latest)
    original = v3.read_bytes()
    original_lineups = lineups.read_bytes()
    assert runner.main(argv) == 0
    assert runner.main(argv) == 0  # repeat is idempotent
    assert v3.read_bytes() == original
    assert lineups.read_bytes() == original_lineups
    with runner._read_only(v4) as conn:
        rows = [dict(row) for row in conn.execute("SELECT * FROM forecast_snapshots")]
    assert len(rows) == 4
    for row in rows:
        assert row["model_version"] == MODEL_VERSION
        payload = json.loads(row["payload_json"])
        assert payload["v3_snapshot_id"] == ids[row["market"]]
        assert payload["lineup_captured_at"] == latest.isoformat()
        assert payload["projected_value"] == payload["v3_projected_value"]
        assert not row["calibrated"]
    newest = NOW - timedelta(minutes=5)
    _add_lineup(lineups, newest, day)
    _add_parent(v3, newest)
    assert runner.main(argv) == 0
    with runner._read_only(v4) as conn:
        assert conn.execute("SELECT COUNT(*) FROM forecast_snapshots").fetchone()[0] == 8

    with pytest.raises(ValueError, match="must not be a source archive"):
        runner.generate(data, v3, v3, lineups, day)

    class PostgameClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return START + timedelta(hours=3)

    monkeypatch.setattr(grade_forecast_archive, "datetime", PostgameClock)
    monkeypatch.setattr(forecast_archive, "_now", lambda: PostgameClock.now())
    (data / "nba" / "games.json").write_text(json.dumps({"games": {"1": {
        "status": "Final", "retrieved_at": (START + timedelta(hours=2)).isoformat(),
        "source": "ESPN", "players": [{"athlete_id": "a", "category": "",
                                       "stats": {"minutes": 30, "points": 19, "rebounds": 10, "assists": 6}}],
    }}}))
    assert runner.main(["--grade-only", "--data-root", str(data), "--archive", str(v4)]) == 0
    with runner._read_only(v4) as conn:
        assert conn.execute("SELECT COUNT(*) FROM forecast_results").fetchone()[0] == 8
        assert conn.execute("SELECT MAX(actual_stat) FROM forecast_results").fetchone()[0] == 35
    with runner._read_only(v3) as conn:
        assert conn.execute("SELECT COUNT(*) FROM forecast_results").fetchone()[0] == 0


def test_pregame_publish_can_persist_v4_without_grading(tmp_path, monkeypatch):
    monkeypatch.setattr(forecast_archive, "_now", lambda: NOW)
    monkeypatch.setattr(runner, "_utc_now", lambda: NOW)

    def unavailable(*args):
        pytest.fail("pregame publisher must leave grading to the daily job")

    monkeypatch.setattr(runner, "grade", unavailable)
    data, v3, v4, lineups = (tmp_path / name for name in ("data", "v3.sqlite", "v4.sqlite", "lineups.sqlite"))
    day = START.astimezone(EASTERN).date()
    (data / "nba").mkdir(parents=True)
    (data / "nba" / "games.json").write_text('{"games": {}}')
    capture = NOW - timedelta(minutes=10)
    _add_lineup(lineups, capture, day)
    _add_parent(v3, capture)
    assert runner.main(["--data-root", str(data), "--archive", str(v4), "--v3-archive", str(v3),
                        "--lineups", str(lineups), "--date", day.isoformat(), "--skip-grade"]) == 0
    with runner._read_only(v4) as conn:
        assert conn.execute("SELECT COUNT(*) FROM forecast_snapshots").fetchone()[0] == 4
