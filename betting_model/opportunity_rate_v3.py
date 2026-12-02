"""Isolated, point-in-time NBA role-conditioned opportunity-rate projections.

This module is deliberately not imported by the v2 generator. Role evidence
and role efficiency use only completed regular-season games dated strictly
before the target calendar date.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .features import _event_time, _market_values, _minutes
from .projection_engine import _clean_history, _finite_nonnegative, project_rolling_mean

ROLE_MARKETS = {"PTS", "REB", "AST", "PRA"}
ROLE_MIN_PLAYER_GAMES = 5
ROLE_LOOKBACK = 10
STARTER_RATE = 0.70
BENCH_RATE = 0.30
ROLE_PRIOR_MIN_PLAYER_GAMES = 100
RECENCY_HALF_LIFE_DAYS = 90
RECENCY_WINDOW_DAYS = 365
PREGAME_MODEL_VERSION = "opportunity-rate-v3-pregame"
EASTERN = ZoneInfo("America/New_York")
FLIP_WEIGHTS = {"confirmed_pregame": 0.75, "projected_depth_chart": 0.50}


def is_prior_game_date(when, cutoff):
    return (when.date() < cutoff.date()
            and when.astimezone(EASTERN).date() < cutoff.astimezone(EASTERN).date())


def build_role_minutes_baselines(games, before_event_time):
    """Use the last 90 days of tagged, played regular-season minutes."""
    cutoff = _event_time(before_event_time)
    recent = cutoff - timedelta(days=90)
    player = defaultdict(list)
    league = defaultdict(list)
    for event_id, game in games.items():
        if not isinstance(game, dict) or game.get("season_type_id") != 2:
            continue
        when = _event_time(game.get("date_utc"))
        if when is None or when < recent or not is_prior_game_date(when, cutoff):
            continue
        grouped = defaultdict(set)
        for row in game.get("players") or []:
            if isinstance(row, dict) and row.get("dnp") is not True and row.get("athlete_id") is not None:
                minutes = _minutes((row.get("stats") or {}).get("minutes"))
                tag = row.get("starter")
                grouped[str(row["athlete_id"])].add((tag if type(tag) is bool else None, minutes))
        for pid, observations in grouped.items():
            if len(observations) != 1:
                continue
            tag, minutes = next(iter(observations))
            if tag is None or minutes is None or minutes <= 0:
                continue
            role = "starter" if tag else "bench"
            player[pid, role].append((when, str(event_id), minutes))
            league[role].append(minutes)
    return (
        {key: sum(row[2] for row in sorted(values)[-5:]) / min(len(values), 5)
         for key, values in player.items() if len(values) >= 3},
        {role: sum(values) / len(values) for role, values in league.items()},
    )



def _decay_weight(when, cutoff):
    age_days = max(0.0, (cutoff.date() - when.date()).days)
    if age_days > RECENCY_WINDOW_DAYS:
        return 0.0
    return 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS)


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
    rate = sum(1 for _, _, starter in recent if starter) / len(recent) if recent else None
    role = ("starter" if rate is not None and len(recent) >= ROLE_MIN_PLAYER_GAMES and rate >= STARTER_RATE
            else "bench" if rate is not None and len(recent) >= ROLE_MIN_PLAYER_GAMES and rate <= BENCH_RATE
            else "unknown")
    return {
        "role": role, "evidence_games": len(recent), "start_rate": rate,
        "classification": "inferred_from_prior_starter_tags", "as_of": cutoff.isoformat(),
    }


def build_role_efficiency_prior(
    games: dict[str, Any], *, market: str, role: str, before_event_time: str,
) -> dict[str, Any]:
    """Build a recency-weighted, minutes-weighted role rate from strictly prior dates."""
    if market not in ROLE_MARKETS or role not in {"starter", "bench"}:
        raise ValueError("unsupported market or role")
    cutoff = _event_time(before_event_time)
    if cutoff is None:
        raise ValueError("before_event_time must be timezone-aware")
    totals = [0.0, 0.0]
    by_player: dict[str, list[float]] = {}
    player_games = 0
    event_ids: set[str] = set()
    for event_id, game in games.items():
        if not isinstance(game, dict) or game.get("season_type_id") != 2:
            continue
        when = _event_time(game.get("date_utc"))
        if when is None or when.date() >= cutoff.date():
            continue
        weight = _decay_weight(when, cutoff)
        if weight <= 0:
            continue
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in game.get("players") or []:
            if isinstance(row, dict) and row.get("dnp") is not True and row.get("athlete_id") is not None:
                grouped.setdefault(str(row["athlete_id"]), []).append(row)
        for pid, rows in grouped.items():
            tags = [row.get("starter") for row in rows]
            if not tags or any(type(tag) is not bool for tag in tags) or len(set(tags)) != 1:
                continue
            if (tags[0] is True) != (role == "starter"):
                continue
            actual, opportunity = _market_values("nba", market, rows)
            if actual is None or opportunity is None or opportunity <= 0:
                continue
            weighted_actual, weighted_opp = actual * weight, opportunity * weight
            totals[0] += weighted_actual
            totals[1] += weighted_opp
            pair = by_player.setdefault(pid, [0.0, 0.0, 0.0])
            pair[0] += weighted_actual
            pair[1] += weighted_opp
            pair[2] += 1
            player_games += 1
            event_ids.add(str(event_id))
    rate = totals[0] / totals[1] if totals[1] else None
    player_rates = [v[0] / v[1] for v in by_player.values() if v[1] > 0]
    if len(player_rates) > 1:
        mean = sum(player_rates) / len(player_rates)
        between_variance = sum((value - mean) ** 2 for value in player_rates) / (len(player_rates) - 1)
    else:
        between_variance = None
    # Empirical-Bayes prior exposure: rate / between-player variance, bounded
    # by a typical player's observed role minutes to avoid treating the entire
    # league history as one player's prior sample.
    typical_player_minutes = sorted(v[1] for v in by_player.values() if v[1] > 0)
    median_player_minutes = (typical_player_minutes[len(typical_player_minutes) // 2]
                             if typical_player_minutes else 0.0)
    prior_strength = None
    if rate is not None and between_variance is not None and between_variance > 0:
        prior_strength = min(rate / between_variance, median_player_minutes)
    return {
        "prior_efficiency": rate, "n_player_games": player_games,
        "n_events": len(event_ids), "n_players": len(by_player),
        "effective_opportunity": totals[1], "between_player_variance": between_variance,
        "prior_strength": prior_strength, "as_of": cutoff.isoformat(),
        "role": role, "market": market,
    }


def _weighted_rate(rows: list[dict[str, Any]]) -> tuple[float | None, float]:
    weighted_actual = weighted_opportunity = 0.0
    for row in rows:
        weight = row.get("weight", 1.0)
        actual = _finite_nonnegative(row.get("actual"))
        opportunity = _finite_nonnegative(row.get("opportunity"))
        if actual is None or opportunity is None or opportunity <= 0 or weight <= 0:
            continue
        weighted_actual += actual * weight
        weighted_opportunity += opportunity * weight
    return (weighted_actual / weighted_opportunity if weighted_opportunity else None,
            weighted_opportunity)


def project_opportunity_rate_v3(
    market: str, history: list[dict[str, Any]], opportunity_history: list[dict[str, Any]],
    *, games: dict[str, Any], player_id: str, before_event_time: str,
    pooled_prior_efficiency: float | None, shrinkage_strength: float,
    role_context: dict[str, Any] | None = None,
    pregame_expected_role: str | None = None,
    pregame_injury_status: str | None = None,
    role_confidence: str | None = None,
    role_minutes_baselines: tuple[dict, dict] | None = None,
) -> dict[str, Any]:
    """Combine v2 opportunity minutes with recency-weighted role efficiency."""
    override = any(value is not None for value in (
        pregame_expected_role, pregame_injury_status, role_confidence,
    ))
    excluded = pregame_injury_status == "OUT" or pregame_expected_role == "out"
    metadata = {
        "is_role_flip": False, "pregame_role_source": role_confidence,
        "pregame_availability_status": "OUT" if excluded else pregame_injury_status,
        "pregame_expected_role": "out" if excluded else pregame_expected_role,
    }
    if excluded:
        return {"ok": False, "reason": "pregame_unavailable", "market": market,
                "model_version": PREGAME_MODEL_VERSION, "availability_status": "OUT",
                "role_metadata": metadata, "calibrated": False}

    cutoff = _event_time(before_event_time)
    if override:
        def prior_row(row):
            when = _event_time(row.get("event_time"))
            return when is not None and is_prior_game_date(when, cutoff)

        history = [row for row in history if prior_row(row)]
        opportunity_history = [row for row in opportunity_history if prior_row(row)]
    if market == "3PM":
        result = project_rolling_mean(market, history, {"projection_input_at": before_event_time})
        result["model_version"] = "opportunity-rate-v3"
        result["role_metadata"] = {"role": "not_applied", "classification": "pooled_v2_rolling_mean",
            "prior_source": "pooled_3pm", "fallback_reason": "pooled_3pm",
            "minutes_source": "not_applicable"}
        if override:
            result["role_metadata"].update(metadata)
        return result
    if market not in ROLE_MARKETS:
        raise ValueError("v3 role priors support PTS, REB, AST and PRA only")
    explicit_role = pregame_expected_role in {"starter", "bench"}
    if override and role_context is None:
        games = {
            event_id: game for event_id, game in games.items()
            if isinstance(game, dict) and (when := _event_time(game.get("date_utc"))) is not None
            and is_prior_game_date(when, cutoff)
        }
    if role_context is None:
        role = classify_pregame_role(games, player_id=player_id, before_event_time=before_event_time)
        prior_role = pregame_expected_role if explicit_role else role["role"]
        role_prior = (build_role_efficiency_prior(games, market=market, role=prior_role,
                       before_event_time=before_event_time)
                      if prior_role in {"starter", "bench"} else None)
    else:
        role = dict(role_context["role"])
        role_prior = role_context.get("role_prior")
        if explicit_role and (role_prior is None or role_prior.get("role") != pregame_expected_role):
            role_prior = build_role_efficiency_prior(
                games, market=market, role=pregame_expected_role, before_event_time=before_event_time,
            )
    historical_role = role["role"]
    if explicit_role:
        metadata["historical_role"] = historical_role
        metadata["is_role_flip"] = historical_role in {"starter", "bench"} and historical_role != pregame_expected_role
        role["role"] = pregame_expected_role
    fallback_reason = None
    if not explicit_role and role["evidence_games"] < ROLE_MIN_PLAYER_GAMES:
        fallback_reason = "fallback_insufficient_player_role_history"
    elif role["role"] == "unknown":
        fallback_reason = "fallback_ambiguous_role"
    elif (role_prior is None or role_prior.get("n_player_games", 0) < ROLE_PRIOR_MIN_PLAYER_GAMES
          or role_prior.get("prior_efficiency") is None):
        fallback_reason = "fallback_insufficient_role_pool"
    use_role = fallback_reason is None
    # Recency-weight the player's own rate history; opportunity minutes are
    # the exposure weights, not an unweighted average of game-level ratios.
    weighted_history = []
    for row in history:
        when = _event_time(row.get("event_time"))
        # Public callers may supply an already-filtered history without
        # timestamps; production/backtest histories always carry event_time.
        if when is None:
            weighted_history.append({**row, "weight": 1.0})
            continue
        if when.date() >= cutoff.date():
            continue
        weight = _decay_weight(when, cutoff)
        if weight > 0:
            weighted_history.append({**row, "weight": weight})
    player_rate, player_effective_minutes = _weighted_rate(weighted_history)
    if player_rate is None:
        return {"ok": False, "reason": "insufficient_weighted_efficiency_history",
                "market": market, "model_version": "opportunity-rate-v3", "calibrated": False}
    prior = role_prior["prior_efficiency"] if use_role else _finite_nonnegative(pooled_prior_efficiency)
    if prior is not None:
        prior_strength = (role_prior.get("prior_strength") if use_role else None)
        if prior_strength is None:
            prior_strength = max(0.0, min(float(shrinkage_strength), 100.0))
        efficiency = ((player_rate * player_effective_minutes + prior * prior_strength)
                      / (player_effective_minutes + prior_strength)
                      if player_effective_minutes + prior_strength > 0 else player_rate)
    else:
        efficiency = player_rate
        prior_strength = 0.0
    # Keep the v2 recent-opportunity mean. The role blend increased minutes
    # MAE for both roles and increased starter underprojection in run 46556031747.
    clean_opportunities = [opp for _, opp in _clean_history(opportunity_history)]
    if len(clean_opportunities) < 3:
        return {"ok": False, "reason": "insufficient_opportunity_history",
                "market": market, "model_version": "opportunity-rate-v3", "calibrated": False}
    minutes = sum(clean_opportunities) / len(clean_opportunities)
    minutes_source = "v2_recent_opportunity"
    if metadata["is_role_flip"]:
        own, league = (role_minutes_baselines if role_minutes_baselines is not None
                       else build_role_minutes_baselines(games, before_event_time))
        target = own.get((str(player_id), pregame_expected_role))
        source = "player_target_role"
        if target is None:
            target = league.get(pregame_expected_role)
            source = "league_target_role"
        if target is not None:
            weight = FLIP_WEIGHTS.get(role_confidence, FLIP_WEIGHTS["projected_depth_chart"])
            minutes = (1 - weight) * minutes + weight * target
            minutes_source = source
            metadata.update(minutes_blend_weight=weight, target_role_minutes=target)
    result = {
        "ok": True, "sport": "nba", "market": market,
        "projected_value": max(0.0, minutes * efficiency),
        "projected_opportunity": max(0.0, minutes),
        "projected_efficiency": max(0.0, efficiency),
        "efficiency_unit": "per opportunity", "n_history": len(history),
        "n_efficiency_history": len(history), "n_opportunity": len(opportunity_history),
        "total_historical_opportunity": player_effective_minutes,
        "effective_opportunity_after_shrinkage": player_effective_minutes + prior_strength,
        "shrinkage_strength": prior_strength, "prior_efficiency": prior,
        "model_version": "opportunity-rate-v3", "calibrated": False,
        "distribution": None, "sigma": None, "interval_80": None, "interval_90": None,
        "projection_input_at": before_event_time,
        "warnings": [],
    }
    result["role_metadata"] = {
        **role, "minutes_source": minutes_source,
        "prior_source": ("starter_prior" if role["role"] == "starter" else "bench_prior")
                        if use_role else "pooled_v2_fallback",
        "fallback_reason": fallback_reason,
        "role_prior_player_games": role_prior.get("n_player_games", 0) if role_prior else 0,
        "role_prior_as_of": role_prior.get("as_of") if role_prior else None,
        "efficiency_history_effective_minutes": player_effective_minutes,
        "prior_effective_minutes": prior_strength,
    }
    if override:
        result["role_metadata"].update(metadata)
        result["availability_status"] = pregame_injury_status
    if not use_role:
        result["warnings"].append(f"{fallback_reason}; pooled v2 prior used")
    if market == "PRA":
        result["warnings"].append("PRA joint residual covariance is not modelled; uncertainty is unavailable")
    return result
