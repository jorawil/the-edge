import sys
from pathlib import Path

import pytest

# Bare `pytest` (tests.yml) does not put the repo root on sys.path the way
# `python -m pytest` does, so `from scripts...` fails at collection with
# ModuleNotFoundError. Same safe pattern as PR #67, pointed at the repo root
# because this test imports the `scripts` package rather than a bare module.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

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
