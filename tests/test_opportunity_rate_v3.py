import pytest
from betting_model.opportunity_rate_v3 import project_opportunity_rate_v3
from betting_model.projection_engine import project_nba, project_rolling_mean

def test_v2_projection_fixture_is_unchanged():
    history = [{"actual": 20, "opportunity": 30}] * 5
    result = project_nba("PTS", history, {"prior_efficiency": 0.5}, shrinkage_strength=5)
    assert result["projected_value"] == pytest.approx(20.322580645161292)
    assert result["projected_opportunity"] == pytest.approx(30.0)
    assert result["projected_efficiency"] == pytest.approx(105 / 155)

def test_3pm_uses_exact_existing_rolling_mean_path():
    history = [{"actual": 2, "opportunity": 6}, {"actual": 1, "opportunity": 4},
               {"actual": 3, "opportunity": 8}]
    v2 = project_rolling_mean("3PM", history, {})
    v3 = project_opportunity_rate_v3("3PM", history, history, games={}, player_id="p1",
        before_event_time="2026-11-30T12:00:00Z", pooled_prior_efficiency=0.3, shrinkage_strength=0)
    assert v3["projected_value"] == v2["projected_value"]
    assert v3["projected_opportunity"] == v2["projected_opportunity"]
    assert v3["projected_efficiency"] == v2["projected_efficiency"]
    assert v3["role_metadata"]["prior_source"] == "pooled_v2_unchanged"

def test_v3_rejects_unapproved_markets():
    with pytest.raises(ValueError):
        project_opportunity_rate_v3("NFL", [], [], games={}, player_id="p1",
            before_event_time="2026-11-30T12:00:00Z", pooled_prior_efficiency=None, shrinkage_strength=0)
