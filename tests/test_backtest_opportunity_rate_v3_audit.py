import pytest

from scripts.backtest_opportunity_rate_v3 import (
    _minutes_rate_decomposition,
    _prior_weight,
)


def test_minutes_and_rate_effects_sum_to_actual_minus_projected():
    result = _minutes_rate_decomposition(30.0, 30.0, 24.0, 24.0)
    assert result["minutes_effect"] + result["rate_effect"] == pytest.approx(-6.0)
    assert result["minutes_bias"] == pytest.approx(-6.0)
    assert result["rate_bias"] == pytest.approx(0.0)


def test_rate_effect_captures_efficiency_only_bias():
    result = _minutes_rate_decomposition(30.0, 30.0, 24.0, 30.0)
    assert result["minutes_effect"] == pytest.approx(0.0)
    assert result["rate_effect"] == pytest.approx(-6.0)


def test_prior_weight_matches_projection_engine_shrinkage_fraction():
    assert _prior_weight(5.0, 95.0, 0.5) == pytest.approx(0.05)
    assert _prior_weight(0.0, 95.0, 0.5) == pytest.approx(0.0)
    assert _prior_weight(5.0, 95.0, None) is None
