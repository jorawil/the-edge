import importlib
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from betting_model import forecast_archive


AS_OF = datetime.fromisoformat("2026-11-25T01:00:00+00:00")
TIPOFF = AS_OF + timedelta(hours=1)
AFTER_GAME = AS_OF + timedelta(hours=5)
REPO = Path(__file__).resolve().parents[1]
EVENT = {
    "event_id": "slate-game",
    "event_start": TIPOFF.isoformat(),
    "home_team_id": "1", "home_team": "IND",
    "away_team_id": "2", "away_team": "CHI",
}


@pytest.fixture
def scripts(monkeypatch):
    # Bare pytest may place only tests/ on the import path.
    monkeypatch.syspath_prepend(str(REPO))
    runner = importlib.import_module("scripts.run_opportunity_rate_v3_shadow")
    diagnostic = importlib.import_module("scripts.diagnose_opportunity_rate_v3_shadow")
    monkeypatch.setattr(runner, "_utc_now", lambda: AS_OF)
    monkeypatch.setattr(forecast_archive, "_now", lambda: AS_OF)

    def upcoming(sport, *, start_day, days):
        assert sport == "nba"
        assert start_day.isoformat() == "2026-11-24"
        assert days == 1
        return [EVENT], []

    monkeypatch.setattr(runner, "upcoming_events", upcoming)
    monkeypatch.setattr(runner, "team_roster", lambda _, team: [
        {"player_id": "p1", "player_name": "A Player"},
        {"player_id": "p2", "player_name": "B Player"},
    ] if team == "1" else [])
    return runner, diagnostic


def player(pid, *, starter=True, points=20, minutes=30, threes=2):
    return {
        "athlete_id": pid, "starter": starter,
        "stats": {"points": points, "rebounds": 6, "assists": 5, "minutes": minutes,
                  "threePointFieldGoalsMade-threePointFieldGoalsAttempted": f"{threes}-5"},
    }


def game(start, players, *, retrieved=None, status="Final"):
    return {
        "date_utc": start.isoformat(), "season_type_id": 2, "status": status,
        "source": "ESPN box score",
        "retrieved_at": (retrieved or (start + timedelta(hours=2))).isoformat(),
        "players": players,
    }


def write_games(root, games):
    target = root / "nba" / "games.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"games": games, "updated": AS_OF.isoformat()}))
    return target


def historical_games():
    players = [player("p1"), player("p2", starter=False)]
    players += [player(f"pool-{i}", points=10 + i) for i in range(20)]
    return {
        str(i): game(TIPOFF - timedelta(days=i), players)
        for i in range(1, 7)
    }


def archive_rows(path):
    with sqlite3.connect(path) as conn:
        return [json.loads(row[0]) for row in conn.execute(
            "SELECT payload_json FROM forecast_snapshots ORDER BY player_id, market"
        )]


def save_live(archive, pid, market, projected, *, forecast_at=AS_OF):
    result = forecast_archive.archive_forecast({
        "sport": "nba", "event_id": EVENT["event_id"], "event_start": EVENT["event_start"],
        "player_id": pid, "market": market, "n_history": 6, "n_opportunity": 5,
        "projected_value": projected, "source": "test live forecast",
        "model_version": ("rolling-mean-v1:nba:3PM:w20:test" if market == "3PM"
                          else f"opportunity-rate-v2:nba:{market}:test"),
        "projection_at": forecast_at.isoformat(),
    }, archive)
    assert result["ok"]
    return result["snapshot_id"]


def test_rerun_keeps_first_forecast_per_date_event_player_market(tmp_path, scripts, monkeypatch):
    runner, _ = scripts
    games = historical_games()
    write_games(tmp_path, games)
    archive = tmp_path / "shadow.sqlite"
    assert runner.generate(tmp_path, archive)["archived"] == 10
    original = archive_rows(archive)

    now = AS_OF + timedelta(minutes=25)
    monkeypatch.setattr(runner, "_utc_now", lambda: now)
    monkeypatch.setattr(forecast_archive, "_now", lambda: now)
    games["1"]["players"] = [player("p1", points=50), player("p2", starter=False)]
    write_games(tmp_path, games)
    second = runner.generate(tmp_path, archive)

    assert second["archived"] == 0
    assert second["duplicates"] == 10
    assert archive_rows(archive) == original
    assert {row["model_version"] for row in original} == {"opportunity-rate-v3"}
    assert {row["market"] for row in original} == {"PTS", "REB", "AST", "PRA", "3PM"}


def test_excludes_same_eastern_slate_same_utc_date_and_unobserved_boxes(tmp_path, scripts):
    runner, _ = scripts
    games = historical_games()
    write_games(tmp_path, games)
    control = tmp_path / "control.sqlite"
    runner.generate(tmp_path, control)

    extreme = [player("p1", starter=False, points=999, minutes=99, threes=9)]
    games.update({
        "same_eastern_date": game(AS_OF - timedelta(hours=4), extreme),
        "same_utc_date": game(AS_OF - timedelta(minutes=30), extreme, retrieved=AS_OF),
        "after_cutoff": game(AS_OF - timedelta(days=1), extreme, retrieved=AFTER_GAME),
        "not_final": game(AS_OF - timedelta(days=1), extreme, status="In Progress"),
        "target": game(TIPOFF, extreme),
    })
    write_games(tmp_path, games)
    shadow = tmp_path / "shadow.sqlite"
    runner.generate(tmp_path, shadow)

    actual = archive_rows(shadow)
    assert actual == archive_rows(control)
    starter_pts = next(row for row in actual if row["player_id"] == "p1" and row["market"] == "PTS")
    assert starter_pts["role_metadata"]["evidence_games"] == 6
    assert starter_pts["role_metadata"]["prior_source"] == "starter_prior"
    assert starter_pts["role_metadata"]["role_prior_player_games"] == 126
    assert starter_pts["projected_opportunity"] == 30


def test_grades_shadow_and_compares_matching_final_rows_without_touching_live(
    tmp_path, scripts, monkeypatch, capsys,
):
    runner, diagnostic = scripts
    games = historical_games()
    games_path = write_games(tmp_path, games)
    shadow = tmp_path / "shadow.sqlite"
    live = tmp_path / "live.sqlite"
    save_live(live, "p1", "PTS", 100, forecast_at=AS_OF - timedelta(minutes=5))
    starter_id = save_live(live, "p1", "PTS", 21)
    save_live(live, "p1", "PTS", 50, forecast_at=AS_OF + timedelta(minutes=1))
    save_live(live, "p2", "PTS", 18)
    save_live(live, "p2", "3PM", 1)
    save_live(live, "live-only", "PTS", 5)
    live_before = live.read_bytes()
    with pytest.raises(ValueError, match="dedicated NBA"):
        runner.generate(tmp_path, live)
    assert live.read_bytes() == live_before

    runner.generate(tmp_path, shadow)
    games[EVENT["event_id"]] = game(TIPOFF, [
        player("p1", points=22), player("p2", starter=False, points=18, threes=0),
        player("live-only", points=5),
    ])
    write_games(tmp_path, games)
    monkeypatch.setattr(runner, "_utc_now", lambda: AFTER_GAME)
    monkeypatch.setattr(runner, "upcoming_events", lambda *args, **kwargs: ([], []))
    monkeypatch.setattr(forecast_archive, "_now", lambda: AFTER_GAME)
    grade_module = importlib.import_module("scripts.grade_forecast_archive")

    class ResultClock(datetime):
        @classmethod
        def now(cls, _tz):
            return AFTER_GAME

    monkeypatch.setattr(grade_module, "datetime", ResultClock)
    monkeypatch.setattr(sys, "argv", ["runner", "--data-root", str(tmp_path), "--archive", str(shadow)])
    runner.main()
    assert json.loads(capsys.readouterr().out)["grading"]["graded"] == 10
    assert live.read_bytes() == live_before

    assert grade_module.grade(live, tmp_path)["graded"] == 6
    assert forecast_archive.attach_forecast_result(
        starter_id, actual_stat=22, game_status="final",
        result_source="ESPN correction", retrieved_at=AFTER_GAME.isoformat(), path=live,
        supersedes_result_id=_result_id(live, starter_id),
    )["ok"]
    live_before = live.read_bytes()
    shadow_before = shadow.read_bytes()
    paired = diagnostic._paired_rows(live, shadow)
    assert {(row["player_id"], row["market"], row["v2"]) for row in paired} == {
        ("p1", "PTS", 21), ("p2", "PTS", 18), ("p2", "3PM", 1),
    }
    report = diagnostic.render(live, shadow, games_path)
    overall, starter, bench = report.split("### ")[1:]
    assert "| PTS | 2 |" in overall
    assert "| PTS | 1 | 1.00 →" in starter
    assert "| PTS | 1 | 0.00 →" in bench
    assert "| 3PM | 1 |" in bench
    assert "— → —" in bench
    assert live.read_bytes() == live_before
    assert shadow.read_bytes() == shadow_before

    assert {row["model_version"] for row in forecast_archive.forecast_metrics(live)["groups"]} == {
        "opportunity-rate-v2:nba:PTS:test", "rolling-mean-v1:nba:3PM:w20:test",
    }


def _result_id(path, snapshot_id):
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT result_id FROM forecast_results WHERE snapshot_id = ?", (snapshot_id,)
        ).fetchone()[0]


@pytest.mark.parametrize("module", ["run_opportunity_rate_v3_shadow", "diagnose_opportunity_rate_v3_shadow"])
def test_workflow_module_entry_point(module):
    result = subprocess.run(
        [sys.executable, "-m", f"scripts.{module}", "--help"],
        cwd=REPO, capture_output=True, text=True, check=True,
    )
    assert "usage:" in result.stdout
