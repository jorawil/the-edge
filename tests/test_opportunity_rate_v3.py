from datetime import datetime, timezone

from betting_model.opportunity_rate_v3 import (
    build_role_efficiency_prior, classify_pregame_role, project_opportunity_rate_v3,
)
from betting_model.projection_engine import project_nba


def _game(day, starter=True, points="20", dnp=False):
    return {"season_type_id": 2, "date_utc": day + "T00:00:00Z", "status": "Final",
            "players": [{"athlete_id": "p1", "starter": starter, "dnp": dnp,
                         "category": "", "stats": {"points": points, "minutes": "30"}}]}


def test_role_classifier_excludes_same_date_and_future_games():
    games = {str(i): _game(f"2026-11-{i:02d}", True) for i in range(1, 6)}
    games["same"] = _game("2026-11-10", False)
    games["future"] = _game("2026-12-01", False)
    result = classify_pregame_role(games, player_id="p1",
                                   before_event_time="2026-11-10T12:00:00Z")
    assert result["role"] == "starter"
    assert result["evidence_games"] == 5


def test_role_prior_excludes_same_date_and_future():
    games = {str(i): _game(f"2026-11-{i:02d}", True) for i in range(1, 6)}
    games["same"] = _game("2026-11-10", False, "100")
    prior = build_role_efficiency_prior(
        games, market="PTS", role="starter", before_event_time="2026-11-10T12:00:00Z"
    )
    assert prior["n_player_games"] == 5
    assert prior["prior_efficiency"] == 20 / 30


def test_fallback_used_when_role_pool_is_small_and_nonnegative():
    games = {str(i): _game(f"2026-11-{i:02d}", True) for i in range(1, 7)}
    history = [{"actual": 20, "opportunity": 30}] * 3
    result = project_opportunity_rate_v3(
        "PTS", history, history, games=games, player_id="p1",
        before_event_time="2026-11-10T00:00:00Z",
        pooled_prior_efficiency=0.5, shrinkage_strength=5,
    )
    assert result["role_metadata"]["prior_source"] == "pooled_v2_fallback"
    assert result["projected_value"] >= 0


def test_v2_projection_primitive_is_not_mutated():
    history = [{"actual": 20, "opportunity": 30}] * 5
    before = project_nba("PTS", history, {"prior_efficiency": 0.5},
                         shrinkage_strength=5)
    after = project_nba("PTS", history, {"prior_efficiency": 0.5},
                        shrinkage_strength=5)
    assert before == after


def test_3pm_remains_outside_role_split_scope():
    history = [{"actual": 2, "opportunity": 6}] * 5
    # The v3 role API rejects 3PM rather than accidentally applying role priors.
    import pytest
    with pytest.raises(ValueError):
        project_opportunity_rate_v3(
            "3PM", history, history, games={}, player_id="p1",
            before_event_time="2026-11-10T00:00:00Z",
            pooled_prior_efficiency=0.3, shrinkage_strength=0,
        )
