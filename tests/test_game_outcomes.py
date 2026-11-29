from datetime import datetime, timezone

import pytest

from betting_model import game_features
from betting_model.game_outcomes import (
    american_moneyline, fit_win_calibrator, project_game,
)
from betting_model import game_outcomes_archive as archive


def _game(event_id, day, home, away, home_score, away_score):
    return {
        "id": event_id, "date_utc": f"{day}T00:00:00Z",
        "home": home, "scores": {home: home_score, away: away_score},
        "source": "fixture",
    }


def test_future_games_cannot_change_prior_features():
    games = [
        _game("1", "2025-01-01", "A", "B", 110, 100),
        _game("2", "2025-01-03", "B", "A", 105, 99),
        _game("3", "2025-01-04", "A", "C", 150, 80),
    ]
    original = game_features.build_game_features(games[:2], "nba")[1]
    with_future = game_features.build_game_features(games, "nba")[1]
    assert original == with_future
    assert with_future["home"]["offense"] == pytest.approx(original["home"]["offense"])


def test_rest_days_and_nba_back_to_back():
    games = [
        _game("1", "2025-01-01", "A", "B", 100, 90),
        _game("2", "2025-01-02", "C", "A", 95, 98),
        _game("3", "2025-01-05", "A", "B", 101, 99),
    ]
    rows = game_features.build_game_features(games, "nba")
    assert rows[1]["away_team"] == "A"
    assert rows[1]["away_rest_days"] == 1
    assert rows[1]["away_back_to_back"] is True
    assert rows[2]["home_rest_days"] == 3
    assert rows[2]["home_back_to_back"] is False


def test_rest_back_to_back_is_nba_only():
    games = [
        _game("1", "2025-01-01", "A", "B", 20, 10),
        _game("2", "2025-01-02", "C", "A", 21, 20),
    ]
    assert game_features.build_game_features(games, "nfl")[1]["away_back_to_back"] is False


def test_fair_spread_total_and_moneyline_math():
    features = {
        "sport": "nba", "event_id": "g1", "home_team": "A", "away_team": "B",
        "date": "2025-01-03", "home_advantage": 2.5,
        "home_rest_days": 3, "away_rest_days": 3,
        "home": {"offense": 120, "defense": 110, "net": 10,
                 "recent_net": 10, "opponent_net": 0},
        "away": {"offense": 110, "defense": 115, "net": -5,
                 "recent_net": -5, "opponent_net": 0},
    }
    result = project_game(features)
    assert result["fair_home_spread"] == pytest.approx(-result["projected_margin"])
    assert result["projected_total"] == pytest.approx(
        result["projected_home_score"] + result["projected_away_score"])
    assert result["home_win_prob"] + result["away_win_prob"] == pytest.approx(1)
    assert american_moneyline(0.5) == -100
    assert american_moneyline(0.6) == -150
    assert american_moneyline(0.4) == 150


def test_calibrator_uses_only_supplied_prior_rows():
    rows = [{"projected_margin": float(i % 7 - 3), "home_win": i % 2 == 0}
            for i in range(40)]
    fitted = fit_win_calibrator(rows, "nba")
    assert fitted["n"] == 40
    assert fitted["slope"] == pytest.approx(0.18)


def test_isolated_archive_append_only_and_does_not_create_player_archive(tmp_path):
    path = tmp_path / "forecasts" / "game_outcomes.sqlite"
    player_archive = tmp_path / "forecasts" / "forecast_archive.sqlite"
    now = datetime(2025, 1, 1, tzinfo=timezone.utc)
    row = {
        "sport": "nba", "event_id": "g1", "home_team": "A", "away_team": "B",
        "scheduled_start_utc": "2025-01-02T00:00:00Z",
        "projected_home_score": 110, "projected_away_score": 105,
        "projected_margin": 5, "fair_home_spread": -5,
        "projected_total": 215, "home_win_prob": 0.6, "away_win_prob": 0.4,
        "fair_home_ml": -150, "fair_away_ml": 150,
        "model_version": "game-outcomes-v1",
        "forecast_timestamp": now.isoformat(), "input_cutoff_timestamp": now.isoformat(),
        "source": "historical-data", "warnings": [],
    }
    saved = archive.archive_forecast(row, path)
    assert saved["ok"]
    assert not player_archive.exists()
    with archive.connect(path) as conn:
        with pytest.raises(Exception, match="game forecasts are immutable"):
            conn.execute("UPDATE game_forecasts SET projected_total=1")
        assert conn.execute("SELECT value FROM game_meta WHERE key='schema_version'").fetchone()[0] == "1"


def test_game_results_are_append_only_and_corrections_supersede(tmp_path):
    path = tmp_path / "game.sqlite"
    result = archive.attach_game_result({
        "sport": "nfl", "event_id": "g2", "actual_home_score": 21,
        "actual_away_score": 17, "status": "final", "result_source": "ESPN",
        "retrieved_at": "2025-01-02T00:00:00Z", "home_team": "H", "away_team": "A",
    }, path)
    assert result["ok"]
    duplicate = archive.attach_game_result({
        "sport": "nfl", "event_id": "g2", "actual_home_score": 20,
        "actual_away_score": 17, "status": "final", "result_source": "correction",
        "retrieved_at": "2025-01-03T00:00:00Z",
    }, path)
    assert not duplicate["ok"]
    corrected = archive.attach_game_result({
        "sport": "nfl", "event_id": "g2", "actual_home_score": 20,
        "actual_away_score": 17, "status": "final", "result_source": "corrected ESPN",
        "retrieved_at": "2025-01-03T00:00:00Z",
        "supersedes_result_id": result["result_id"],
    }, path)
    assert corrected["ok"]
    with archive.connect(path) as conn:
        with pytest.raises(Exception, match="game results are immutable"):
            conn.execute("UPDATE game_results SET actual_total=1")


def test_same_day_results_do_not_leak_between_games():
    games = [
        _game("a", "2025-01-01", "A", "B", 150, 90),
        _game("b", "2025-01-01", "C", "A", 80, 70),
        _game("c", "2025-01-02", "A", "B", 100, 100),
    ]
    rows = game_features.build_game_features(games, "nba")
    first_day_rows = rows[:2]
    assert first_day_rows[0]["home"]["season_games"] == 0
    assert first_day_rows[1]["away"]["season_games"] == 0
    assert rows[2]["home"]["season_games"] == 2


def test_season_to_date_ratings_reset_but_rest_carries_forward():
    first = _game("a", "2025-04-10", "A", "B", 140, 100)
    first["season_year"] = 2025
    second = _game("b", "2025-10-20", "C", "A", 110, 100)
    second["season_year"] = 2026
    third = _game("c", "2025-10-22", "A", "B", 110, 105)
    third["season_year"] = 2026
    rows = game_features.build_game_features([first, second, third], "nba")
    assert rows[1]["away"]["season_games"] == 0
    assert rows[1]["away_rest_days"] == 193
    assert rows[2]["home"]["season_games"] == 1


def test_upcoming_matchup_features_use_prior_games_only():
    history = [
        _game("old", "2025-01-01", "A", "B", 120, 100),
        _game("later", "2025-01-10", "A", "C", 160, 80),
    ]
    feature = game_features.build_matchup_features(
        history[:1], "nba", home_team="A", away_team="B",
        scheduled_start_utc="2025-01-03T19:00:00Z", event_id="future",
    )
    assert feature["event_id"] == "future"
    assert feature["scheduled_start_utc"] == "2025-01-03T19:00:00Z"
    assert feature["home"]["season_games"] == 1
    assert feature["actual_home_score"] == 0
