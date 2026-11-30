"""Isolated, point-in-time NBA starter/bench efficiency priors for v3.

This module is deliberately not imported by the v2 generator. Every lookup
uses completed regular-season games strictly earlier than the target date.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .features import _event_time, _market_values
from .projection_engine import project_nba, project_rolling_mean

ROLE_MARKETS = {"PTS", "REB", "AST", "PRA"}
ROLE_MIN_PLAYER_GAMES = 5
ROLE_LOOKBACK = 10
STARTER_RATE = 0.70
BENCH_RATE = 0.30
ROLE_PRIOR_MIN_PLAYER_GAMES = 100


def classify_pregame_role(
    games: dict[str, Any], *, player_id: str, before_event_time: str,
) -> dict[str, Any]:
    """Infer role from up to ten prior played games; same-date games are excluded."""
    cutoff = _event_time(before_event_time)
    if cutoff is None:
        raise ValueError("before_event_time must be timezone-aware")
    rows = []
    for event_id, game in games.items():
        if not isinstance(game, dict) or game.get("season_type_id") != 2:
            continue
        when = _event_time(game.get("date_utc"))
        if when is None or when.date() >= cutoff.date():
            continue
        player_rows = [r for r in game.get("players") or []
                       if isinstance(r, dict)
                       and str(r.get("athlete_id") or "") == str(player_id)
                       and r.get("dnp") is not True]
        if not player_rows:
            continue
        tags = [r.get("starter") for r in player_rows]
        if not tags or any(type(tag) is not bool for tag in tags) or len(set(tags)) != 1:
            continue
        rows.append((when, str(event_id), tags[0]))
    rows.sort(key=lambda x: (x[0], x[1]))
    recent = rows[-ROLE_LOOKBACK:]
    if len(recent) < ROLE_MIN_PLAYER_GAMES:
        role = "unknown"
    else:
        rate = sum(1 for _, _, starter in recent if starter) / len(recent)
        role = "starter" if rate >= STARTER_RATE else "bench" if rate <= BENCH_RATE else "unknown"
    return {
        "role": role, "evidence_games": len(recent),
        "start_rate": (sum(1 for _, _, starter in recent if starter) / len(recent)) if recent else None,
        "classification": "inferred_from_prior_starter_tags",
        "as_of": cutoff.isoformat(),
    }


def build_role_efficiency_prior(
    games: dict[str, Any], *, market: str, role: str, before_event_time: str,
) -> dict[str, Any]:
    """Aggregate official prior role-tagged player-games strictly before cutoff."""
    if market not in ROLE_MARKETS or role not in {"starter", "bench"}:
        raise ValueError("unsupported market or role")
    cutoff = _event_time(before_event_time)
    if cutoff is None:
        raise ValueError("before_event_time must be timezone-aware")
    actual_total = opportunity_total = 0.0
    player_games = 0
    event_ids: set[str] = set()
    for event_id, game in games.items():
        if not isinstance(game, dict) or game.get("season_type_id") != 2:
            continue
        when = _event_time(game.get("date_utc"))
        if when is None or when.date() >= cutoff.date():
            continue
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in game.get("players") or []:
            if (isinstance(row, dict) and row.get("dnp") is not True
                    and row.get("athlete_id") is not None):
                grouped.setdefault(str(row["athlete_id"]), []).append(row)
        for rows in grouped.values():
            tags = [row.get("starter") for row in rows]
            if not tags or any(type(tag) is not bool for tag in tags) or len(set(tags)) != 1:
                continue
            if (tags[0] is True) != (role == "starter"):
                continue
            actual, opportunity = _market_values("nba", market, rows)
            if actual is None or opportunity is None or opportunity <= 0:
                continue
            actual_total += actual
            opportunity_total += opportunity
            player_games += 1
            event_ids.add(str(event_id))
    return {
        "prior_efficiency": actual_total / opportunity_total if opportunity_total else None,
        "n_player_games": player_games, "n_events": len(event_ids),
        "as_of": cutoff.isoformat(), "role": role, "market": market,
    }


def project_opportunity_rate_v3(
    market: str, history: list[dict[str, Any]], opportunity_history: list[dict[str, Any]],
    *, games: dict[str, Any], player_id: str, before_event_time: str,
    pooled_prior_efficiency: float | None, shrinkage_strength: float,
    role_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply role prior when both player-role evidence and role-pool size qualify."""
    if market == "3PM":
        result = project_rolling_mean(market, history, {"projection_input_at": before_event_time})
        result["model_version"] = "opportunity-rate-v3"
        result["role_metadata"] = {"role": "not_applied",
            "classification": "pooled_v2_rolling_mean", "prior_source": "pooled_3pm", "fallback_reason": "pooled_3pm"}
        return result
    if market not in ROLE_MARKETS:
        raise ValueError("v3 role priors support PTS, REB, AST and PRA only")
    if role_context is None:
        role = classify_pregame_role(
            games, player_id=player_id, before_event_time=before_event_time,
        )
        role_prior = build_role_efficiency_prior(
            games, market=market, role=role["role"], before_event_time=before_event_time,
        ) if role["role"] in {"starter", "bench"} else None
    else:
        # The offline walk-forward runner supplies a date-ordered snapshot built
        # strictly from games dated before the target date. Production callers
        # retain the original self-contained lookup behavior.
        role = dict(role_context["role"])
        role_prior = role_context.get("role_prior")
    if role["evidence_games"] < ROLE_MIN_PLAYER_GAMES:
        fallback_reason = "fallback_insufficient_player_role_history"
    elif role["role"] == "unknown":
        fallback_reason = "fallback_ambiguous_role"
    elif role_prior is None or role_prior["n_player_games"] < ROLE_PRIOR_MIN_PLAYER_GAMES or role_prior["prior_efficiency"] is None:
        fallback_reason = "fallback_insufficient_role_pool"
    else:
        fallback_reason = None
    use_role = fallback_reason is None
    prior = role_prior["prior_efficiency"] if use_role else pooled_prior_efficiency
    result = project_nba(
        market, history,
        {"prior_efficiency": prior, "projection_input_at": before_event_time},
        shrinkage_strength=max(0.0, min(float(shrinkage_strength), 100.0)),
        opportunity_history=opportunity_history,
    )
    if result.get("ok"):
        result["projected_value"] = max(0.0, result["projected_value"])
    result.update({
        "model_version": "opportunity-rate-v3",
        "role_metadata": {
            **role, "prior_source": ("starter_prior" if role["role"] == "starter" else "bench_prior") if use_role else "pooled_v2_fallback",
            "fallback_reason": fallback_reason,
            "role_prior_player_games": role_prior["n_player_games"] if role_prior else 0,
            "role_prior_as_of": role_prior["as_of"] if role_prior else None,
        },
    })
    if not use_role:
        result.setdefault("warnings", []).append(
            f"{fallback_reason}; pooled v2 prior used"
        )
    return result
