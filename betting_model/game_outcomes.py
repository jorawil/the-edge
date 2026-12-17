"""Game-level score, spread, total, win probability, and moneyline model."""
from __future__ import annotations

import math
from typing import Any, Iterable

MODEL_VERSION = "game-outcomes-v1"
CALIBRATION_WINDOW = 500
DEFAULT_MARGIN_SCALE = {"nba": 0.18, "nfl": 0.16}


def _sigmoid(value: float) -> float:
    if value >= 0:
        z = math.exp(-min(value, 700))
        return 1.0 / (1.0 + z)
    z = math.exp(max(value, -700))
    return z / (1.0 + z)


def american_moneyline(probability: float) -> int:
    """Convert a fair probability (no vig) to standard American odds."""
    if isinstance(probability, bool) or not 0 < float(probability) < 1:
        raise ValueError("probability must be strictly between 0 and 1")
    p = float(probability)
    if p >= 0.5:
        return -int(round(100 * p / (1 - p)))
    return int(round(100 * (1 - p) / p))


def fit_win_calibrator(prior_games: Iterable[dict[str, Any]], sport: str) -> dict[str, float]:
    """Fit regularized logistic mapping on previously completed game margins only."""
    rows = [r for r in prior_games if r.get("projected_margin") is not None
            and r.get("home_win") is not None]
    # A rolling prior-only window keeps walk-forward fitting bounded on multi-season logs.
    rows = rows[-CALIBRATION_WINDOW:]
    default_scale = DEFAULT_MARGIN_SCALE[sport]
    if len(rows) < 50:
        return {"intercept": 0.0, "slope": default_scale, "n": float(len(rows))}
    intercept, slope = 0.0, default_scale
    # Newton updates for the two-parameter logistic likelihood.
    for _ in range(20):
        g0 = g1 = h00 = h01 = h11 = 0.0
        for row in rows:
            x = max(-60.0, min(60.0, float(row["projected_margin"])))
            y = 1.0 if row["home_win"] else 0.0
            p = _sigmoid(intercept + slope * x)
            w = max(1e-6, p * (1 - p))
            g0 += y - p
            g1 += (y - p) * x
            h00 += w
            h01 += w * x
            h11 += w * x * x
        # Weak ridge keeps small/imbalanced samples numerically stable.
        h00 += 0.01
        h11 += 0.05
        det = h00 * h11 - h01 * h01
        if abs(det) < 1e-10:
            break
        d0 = (g0 * h11 - g1 * h01) / det
        d1 = (g1 * h00 - g0 * h01) / det
        intercept += max(-1.0, min(1.0, d0))
        slope += max(-0.05, min(0.05, d1))
        slope = max(0.005, min(1.0, slope))
        if abs(d0) + abs(d1) < 1e-7:
            break
    return {"intercept": intercept, "slope": slope, "n": float(len(rows))}


def project_game(features: dict[str, Any], *, calibrator: dict[str, float] | None = None) -> dict[str, Any]:
    sport = str(features["sport"]).lower()
    if sport not in {"nba", "nfl"}:
        raise ValueError("sport must be nba or nfl")
    home, away = features["home"], features["away"]
    league = 113.0 if sport == "nba" else 22.0
    home_adv = float(features.get("home_advantage") or (2.5 if sport == "nba" else 1.5))
    # Offense/defense ratings are point rates; blending them reduces single-side noise.
    home_score = (float(home["offense"]) + float(away["defense"])) / 2.0
    away_score = (float(away["offense"]) + float(home["defense"])) / 2.0
    # Modest recent-form and opponent-strength adjustments, all computed pregame.
    home_score += 0.12 * (float(home["recent_net"]) - float(away["recent_net"]))
    away_score -= 0.12 * (float(home["recent_net"]) - float(away["recent_net"]))
    home_score += 0.08 * (float(home["opponent_net"]) - float(away["opponent_net"]))
    away_score -= 0.08 * (float(home["opponent_net"]) - float(away["opponent_net"]))
    home_rest = features.get("home_rest_days")
    away_rest = features.get("away_rest_days")
    if sport == "nba":
        if home_rest is not None and home_rest <= 1:
            home_score -= 1.1
        if away_rest is not None and away_rest <= 1:
            away_score -= 1.1
        if home_rest is not None and away_rest is not None:
            rest_edge = max(-2, min(2, (home_rest - away_rest) * 0.25))
            home_score += rest_edge
            away_score -= rest_edge
    if sport == "nba":
        # Optional, pre-tip NBA injury overlay. Morning forecasts and historical
        # calibration have no such feature and preserve their existing behavior.
        home_score -= float(features.get("home_out_offense_penalty", 0.0))
        away_score -= float(features.get("away_out_offense_penalty", 0.0))
    home_score += home_adv / 2.0
    away_score -= home_adv / 2.0
    # Bound pathological early-season projections without changing historical inputs.
    floor = 65.0 if sport == "nba" else 3.0
    ceiling = 165.0 if sport == "nba" else 55.0
    home_score = max(floor, min(ceiling, home_score))
    away_score = max(floor, min(ceiling, away_score))
    margin = home_score - away_score
    model = calibrator or {"intercept": 0.0, "slope": DEFAULT_MARGIN_SCALE[sport], "n": 0.0}
    home_prob = _sigmoid(float(model["intercept"]) + float(model["slope"]) * margin)
    home_prob = min(0.999, max(0.001, home_prob))
    return {
        "sport": sport, "event_id": features.get("event_id"),
        "home_team": features.get("home_team"), "away_team": features.get("away_team"),
        "scheduled_start_utc": features.get("scheduled_start_utc") or features.get("date"),
        "projected_home_score": round(home_score, 3),
        "projected_away_score": round(away_score, 3),
        "projected_margin": round(margin, 3),
        "fair_home_spread": round(-margin, 3),
        "projected_total": round(home_score + away_score, 3),
        "home_win_prob": home_prob, "away_win_prob": 1.0 - home_prob,
        "fair_home_ml": american_moneyline(home_prob),
        "fair_away_ml": american_moneyline(1.0 - home_prob),
        "model_version": MODEL_VERSION,
        "calibrator_n": int(model.get("n", 0)),
    }
