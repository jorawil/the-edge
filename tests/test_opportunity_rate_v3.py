from betting_model.opportunity_rate_v3 import (
    build_role_efficiency_prior, build_role_minutes_context,
    classify_pregame_role, project_opportunity_rate_v3,
)
from betting_model.projection_engine import project_nba, project_rolling_mean
import pytest


def _game(day, starter=True, points="20", minutes="30", dnp=False, player_id="p1"):
    return {
        "season_type_id": 2, "date_utc": day + "T00:00:00Z", "status": "Final",
        "players": [{"athlete_id": player_id, "starter": starter, "dnp": dnp,
                     "category": "", "stats": {} if dnp else
                     {"points": points, "minutes": minutes, "rebounds": "5", "assists": "4"}}],
    }


def _history(actual=20, minutes=30, count=5):
    return [{"actual": actual, "opportunity": minutes} for _ in range(count)]


def test_role_classifier_excludes_same_date_and_future_games():
    games = {str(i): _game(f"2026-11-{i:02d}", True) for i in range(1, 6)}
    games["same"] = _game("2026-11-10", False)
    games["future"] = _game("2026-12-01", False)
    result = classify_pregame_role(games, player_id="p1",
                                   before_event_time="2026-11-10T12:00:00Z")
    assert result["role"] == "starter"
    assert result["evidence_games"] == 5


def test_role_prior_excludes_same_date_and_future_games():
    games = {str(i): _game(f"2026-11-{i:02d}", True) for i in range(1, 6)}
    games["same"] = _game("2026-11-10", False, "100")
    games["future"] = _game("2026-12-01", True, "100")
    prior = build_role_efficiency_prior(
        games, market="PTS", role="starter", before_event_time="2026-11-10T12:00:00Z"
    )
    assert prior["n_player_games"] == 5
    assert prior["prior_efficiency"] == pytest.approx(20 / 30)


def test_role_minutes_context_excludes_same_date_and_future_games():
    games = {str(i): _game(f"2026-11-{i:02d}", True, minutes="30") for i in range(1, 6)}
    games["same"] = _game("2026-11-10", True, minutes="48")
    games["future"] = _game("2026-12-01", True, minutes="48")
    context = build_role_minutes_context(
        games, player_id="p1", role="starter", before_event_time="2026-11-10T20:00:00Z"
    )
    assert len(context["role_minutes_history"]) == 5
    assert all(row["actual"] == 30 for row in context["role_minutes_history"])


def test_role_specific_prior_requires_minimum_pool_and_player_evidence():
    games = {}
    for i in range(1, 102):
        day = f"2026-01-{(i % 28) + 1:02d}"
        games[str(i)] = _game(day, True, "30", player_id=f"other-{i}")
    for i in range(1, 7):
        games[f"target-{i}"] = _game(f"2026-02-{i:02d}", True, "20")
    history = _history()
    result = project_opportunity_rate_v3(
        "PTS", history, history, games=games, player_id="p1",
        before_event_time="2026-03-01T00:00:00Z",
        pooled_prior_efficiency=0.5, shrinkage_strength=5,
    )
    assert result["role_metadata"]["prior_source"] == "starter_prior"
    assert result["projected_value"] >= 0
    v2 = project_nba("PTS", history, {"prior_efficiency": 0.5},
                    shrinkage_strength=5, opportunity_history=history)
    assert result["projected_value"] != pytest.approx(v2["projected_value"])


def test_role_conditioned_minutes_blend_same_role_and_overall_recent_history():
    role_context = {
        "role": {"role": "starter", "evidence_games": 5, "start_rate": 1.0},
        "role_prior": {"prior_efficiency": 0.7, "n_player_games": 150,
                       "prior_strength": 0.0, "as_of": "2026-11-10T00:00:00+00:00"},
        "minutes_context": {
            "role_minutes_history": [
                {"actual": 30, "weight": 1.0}, {"actual": 32, "weight": 1.0}
            ],
            "overall_minutes_history": [
                {"actual": 15, "weight": 1.0}, {"actual": 16, "weight": 1.0}
            ],
            "role_minutes_baseline": 30.0,
        },
    }
    result = project_opportunity_rate_v3(
        "PTS", _history(), _history(), games={}, player_id="p1",
        before_event_time="2026-11-10T00:00:00Z",
        pooled_prior_efficiency=0.5, shrinkage_strength=5,
        role_context=role_context,
    )
    assert result["projected_opportunity"] > 16
    assert result["projected_opportunity"] < 31
    assert result["role_metadata"]["minutes_source"] == "same_role_blended"


def test_unknown_role_falls_back_to_pooled_prior_and_v2_minutes():
    games = {str(i): _game(f"2026-11-{i:02d}", None) for i in range(1, 6)}
    history = _history(minutes=20)
    result = project_opportunity_rate_v3(
        "PTS", history, history, games=games, player_id="p1",
        before_event_time="2026-11-10T00:00:00Z",
        pooled_prior_efficiency=0.5, shrinkage_strength=5,
    )
    assert result["role_metadata"]["prior_source"] == "pooled_v2_fallback"
    assert result["role_metadata"]["minutes_source"] == "v2_fallback"
    assert result["projected_opportunity"] == pytest.approx(20)


def test_same_date_role_context_cannot_change_role_or_minutes():
    games = {str(i): _game(f"2026-11-{i:02d}", True, minutes="30") for i in range(1, 6)}
    baseline = build_role_minutes_context(
        games, player_id="p1", role="starter", before_event_time="2026-11-10T00:00:00Z"
    )
    games["same-date"] = _game("2026-11-10", False, minutes="8")
    changed = build_role_minutes_context(
        games, player_id="p1", role="starter", before_event_time="2026-11-10T23:59:00Z"
    )
    assert len(changed["role_minutes_history"]) == len(baseline["role_minutes_history"])
    assert changed["role_minutes_baseline"] == pytest.approx(baseline["role_minutes_baseline"])


def test_v2_projection_fixture_is_unchanged():
    history = _history()
    result = project_nba("PTS", history, {"prior_efficiency": 0.5}, shrinkage_strength=5)
    assert result["projected_value"] == pytest.approx((102.5 / 155) * 30)
    assert result["projected_opportunity"] == pytest.approx(30.0)
    assert result["projected_efficiency"] == pytest.approx(102.5 / 155)


def test_3pm_uses_exact_existing_rolling_mean_path():
    history = [{"actual": 2, "opportunity": 6}, {"actual": 1, "opportunity": 4},
               {"actual": 3, "opportunity": 8}]
    v2 = project_rolling_mean("3PM", history, {})
    v3 = project_opportunity_rate_v3(
        "3PM", history, history, games={}, player_id="p1",
        before_event_time="2026-11-30T12:00:00Z",
        pooled_prior_efficiency=0.3, shrinkage_strength=0,
    )
    assert v3["projected_value"] == v2["projected_value"]
    assert v3["projected_opportunity"] == v2["projected_opportunity"]
    assert v3["projected_efficiency"] == v2["projected_efficiency"]
    assert v3["role_metadata"]["prior_source"] == "pooled_3pm"


def test_v3_rejects_unapproved_markets():
    with pytest.raises(ValueError):
        project_opportunity_rate_v3(
            "NFL", [], [], games={}, player_id="p1",
            before_event_time="2026-11-30T12:00:00Z",
            pooled_prior_efficiency=None, shrinkage_strength=0,
        )


def test_role_prior_excludes_all_same_date_games_even_before_tipoff():
    games = {str(i): _game(f"2026-11-{i:02d}", True) for i in range(1, 6)}
    games["same_date_early"] = _game("2026-11-10", True, "100")
    prior = build_role_efficiency_prior(
        games, market="PTS", role="starter",
        before_event_time="2026-11-10T20:00:00Z",
    )
    assert prior["n_player_games"] == 5
    assert prior["prior_efficiency"] == pytest.approx(20 / 30)
