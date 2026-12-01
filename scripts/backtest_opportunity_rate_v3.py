"""Read-only, incremental walk-forward audit for opportunity-rate-v3."""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from betting_model.features import _event_time, _market_values
from betting_model.opportunity_rate_v3 import (
    ROLE_LOOKBACK, ROLE_MIN_PLAYER_GAMES, STARTER_RATE, BENCH_RATE,
    RECENCY_HALF_LIFE_DAYS, RECENCY_WINDOW_DAYS, project_opportunity_rate_v3,
)
from betting_model.projection_engine import project_rolling_mean

SELECTIONS = {
    "PTS": (5, 20, 5.0), "REB": (5, 20, 20.0),
    "AST": (5, 20, 0.0), "PRA": (5, 20, 5.0),
    "3PM": (20, 20, 0.0),
}
ROLE_MARKETS = ("PTS", "REB", "AST", "PRA")


def _minutes_rate_decomposition(projected_value, projected_minutes, actual_value, actual_minutes):
    """Symmetric two-factor decomposition; minutes and rate effects sum to total bias."""
    values = (projected_value, projected_minutes, actual_value, actual_minutes)
    if any(value is None for value in values):
        return None
    projected_value, projected_minutes, actual_value, actual_minutes = map(float, values)
    if projected_minutes <= 0 or actual_minutes <= 0:
        return None
    projected_rate = projected_value / projected_minutes
    actual_rate = actual_value / actual_minutes
    minutes_effect = (actual_minutes - projected_minutes) * (actual_rate + projected_rate) / 2
    rate_effect = (actual_rate - projected_rate) * (actual_minutes + projected_minutes) / 2
    return {
        "projected_minutes": projected_minutes, "actual_minutes": actual_minutes,
        "projected_rate": projected_rate, "actual_rate": actual_rate,
        "minutes_bias": actual_minutes - projected_minutes,
        "minutes_abs_error": abs(actual_minutes - projected_minutes),
        "rate_bias": actual_rate - projected_rate,
        "minutes_effect": minutes_effect, "rate_effect": rate_effect,
    }


def _prior_weight(shrinkage_strength, total_historical_opportunity, prior_efficiency):
    """Fraction of the efficiency estimate's weight supplied by its prior."""
    if prior_efficiency is None or total_historical_opportunity is None:
        return None
    denominator = float(total_historical_opportunity) + float(shrinkage_strength)
    return float(shrinkage_strength) / denominator if denominator > 0 else None


def _rows(path):
    uri = f"file:{quote(str(Path(path).resolve()))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("""
          WITH active AS (SELECT r.* FROM forecast_results r WHERE r.game_status='final'
            AND r.actual_stat IS NOT NULL AND NOT EXISTS
            (SELECT 1 FROM forecast_results n WHERE n.supersedes_result_id=r.result_id)),
          ranked AS (SELECT s.*, a.actual_stat, ROW_NUMBER() OVER
            (PARTITION BY s.event_id,s.player_id,s.market,s.model_version
             ORDER BY s.projection_at DESC,s.archived_at DESC) rn
            FROM forecast_snapshots s JOIN active a USING(snapshot_id)
            WHERE lower(s.sport)='nba')
          SELECT * FROM ranked WHERE rn=1
        """)]
    finally:
        conn.close()


def _game_records(games):
    """One chronological materialization; later cursors never rescan games."""
    records = []
    for event_id, game in games.items():
        if not isinstance(game, dict) or game.get("season_type_id") != 2:
            continue
        when = _event_time(game.get("date_utc"))
        if when is not None:
            records.append((when, str(event_id), game))
    records.sort(key=lambda item: (item[0], item[1]))
    return records


class _WalkForwardIndex:
    """Two monotonic cursors: timestamp history and strict prior-date role data."""

    def __init__(self, games):
        self.records = _game_records(games)
        self.history_cursor = 0
        self.role_cursor = 0
        self.histories = defaultdict(list)
        self.league_totals = defaultdict(lambda: [0.0, 0.0])
        self.role_tags = defaultdict(lambda: deque(maxlen=ROLE_LOOKBACK))
        self.role_totals = defaultdict(lambda: [0.0, 0.0, 0])
        self.role_samples = defaultdict(list)
        self.role_minutes_samples = defaultdict(list)
        self.player_role_minutes = defaultdict(list)
        self.role_prior_cache = {}
        self.role_minutes_baseline_cache = {}
        self.role_events = 0

    @staticmethod
    def _players(game, *, role_semantics=False):
        grouped = defaultdict(list)
        for row in game.get("players") or []:
            if not isinstance(row, dict):
                continue
            eligible = (row.get("dnp") is not True) if role_semantics else (not row.get("dnp"))
            if eligible and row.get("athlete_id") is not None:
                grouped[str(row["athlete_id"])].append(row)
        return grouped

    def advance(self, target_time):
        cutoff = _event_time(target_time)
        if cutoff is None:
            raise ValueError(f"Invalid target event time: {target_time!r}")

        # Preserve the established player-history semantics: timestamp < kickoff.
        while (self.history_cursor < len(self.records)
               and self.records[self.history_cursor][0] < cutoff):
            when, event_id, game = self.records[self.history_cursor]
            for pid, player_rows in self._players(game).items():
                for market in (*ROLE_MARKETS, "3PM"):
                    actual, opportunity = _market_values("nba", market, player_rows)
                    if actual is None or opportunity is None or (opportunity == 0 and actual > 0):
                        continue
                    self.histories[(pid, market)].append({
                        "event_id": event_id, "event_time": when.isoformat(),
                        "actual": actual, "opportunity": opportunity,
                        "team": next((row.get("team") for row in player_rows if row.get("team")), None),
                    })
                    self.league_totals[market][0] += actual
                    self.league_totals[market][1] += opportunity
            self.history_cursor += 1

        # Role evidence and role-pool priors use DATE < target DATE, never
        # earlier tip-offs on the same calendar date.
        while (self.role_cursor < len(self.records)
               and self.records[self.role_cursor][0].date() < cutoff.date()):
            _, event_id, game = self.records[self.role_cursor]
            grouped = self._players(game, role_semantics=True)
            valid_roles = {}
            for pid, player_rows in grouped.items():
                tags = [row.get("starter") for row in player_rows]
                if tags and all(type(tag) is bool for tag in tags) and len(set(tags)) == 1:
                    role = "starter" if tags[0] else "bench"
                    self.role_tags[pid].append(tags[0])
                    valid_roles[pid] = role
            for pid, role in valid_roles.items():
                for market in ROLE_MARKETS:
                    actual, opportunity = _market_values("nba", market, grouped[pid])
                    if actual is None or opportunity is None or opportunity <= 0:
                        continue
                    total = self.role_totals[(role, market)]
                    total[0] += actual
                    total[1] += opportunity
                    total[2] += 1
                    self.role_samples[(role, market)].append(
                        (self.records[self.role_cursor][0], pid, actual, opportunity, str(event_id))
                    )
                minutes = _market_values("nba", "PTS", grouped[pid])[1]
                if minutes is not None and minutes > 0:
                    sample = (self.records[self.role_cursor][0], pid, minutes)
                    self.role_minutes_samples[role].append(sample)
                    self.player_role_minutes[(pid, role)].append(sample)
            self.role_cursor += 1

    def player_history(self, pid, market):
        return self.histories.get((str(pid), market), [])

    def league_prior(self, market):
        actual, opportunity = self.league_totals[market]
        return actual / opportunity if opportunity > 0 else None

    def role_context(self, pid, market, target_time):
        tags = list(self.role_tags.get(str(pid), ()))
        if len(tags) < ROLE_MIN_PLAYER_GAMES:
            role = "unknown"
        else:
            rate = sum(tags) / len(tags)
            role = ("starter" if rate >= STARTER_RATE else
                    "bench" if rate <= BENCH_RATE else "unknown")
        role_info = {
            "role": role, "evidence_games": len(tags),
            "start_rate": (sum(tags) / len(tags)) if tags else None,
            "classification": "inferred_from_prior_starter_tags",
            "as_of": _event_time(target_time).isoformat(),
        }
        prior = None
        minutes_context = None
        if role in {"starter", "bench"}:
            cutoff = _event_time(target_time)
            cache_key = (cutoff.date(), role, market)
            if cache_key not in self.role_prior_cache:
                weighted_actual = weighted_opportunity = 0.0
                by_player = defaultdict(lambda: [0.0, 0.0])
                n_games = 0
                event_ids = set()
                for when, player_id, actual, opportunity, event_id in self.role_samples[(role, market)]:
                    age = (cutoff.date() - when.date()).days
                    if age < 0 or age > RECENCY_WINDOW_DAYS:
                        continue
                    weight = 0.5 ** (age / RECENCY_HALF_LIFE_DAYS)
                    weighted_actual += actual * weight
                    weighted_opportunity += opportunity * weight
                    by_player[player_id][0] += actual * weight
                    by_player[player_id][1] += opportunity * weight
                    n_games += 1
                    event_ids.add(event_id)
                player_rates = [v[0] / v[1] for v in by_player.values() if v[1] > 0]
                variance = None
                if len(player_rates) > 1:
                    mean_rate = sum(player_rates) / len(player_rates)
                    variance = sum((x - mean_rate) ** 2 for x in player_rates) / (len(player_rates) - 1)
                exposures = sorted(v[1] for v in by_player.values() if v[1] > 0)
                typical_exposure = exposures[len(exposures) // 2] if exposures else 0.0
                prior_rate = weighted_actual / weighted_opportunity if weighted_opportunity else None
                prior_strength = (min(prior_rate / variance, typical_exposure)
                                  if prior_rate is not None and variance is not None and variance > 0
                                  else None)
                self.role_prior_cache[cache_key] = {
                    "prior_efficiency": prior_rate, "n_player_games": n_games,
                    "n_events": len(event_ids), "n_players": len(by_player),
                    "effective_opportunity": weighted_opportunity,
                    "between_player_variance": variance, "prior_strength": prior_strength,
                    "as_of": cutoff.isoformat(), "role": role, "market": market,
                }
            prior = self.role_prior_cache[cache_key]

            def recency_rows(samples):
                selected = []
                for when, sample_pid, value in samples:
                    age = (cutoff.date() - when.date()).days
                    if 0 <= age <= RECENCY_WINDOW_DAYS:
                        selected.append({"actual": value, "opportunity": 1.0,
                                         "weight": 0.5 ** (age / RECENCY_HALF_LIFE_DAYS),
                                         "event_time": when.isoformat()})
                return selected
            role_player_samples = self.player_role_minutes[(str(pid), role)]
            overall_samples = [
                (_event_time(row["event_time"]), str(pid), row["opportunity"])
                for row in self.player_history(pid, "PTS")
                if _event_time(row.get("event_time")) is not None
                and _event_time(row["event_time"]).date() < cutoff.date()
            ][-ROLE_LOOKBACK:]
            baseline_key = (cutoff.date(), role)
            if baseline_key not in self.role_minutes_baseline_cache:
                baseline_rows = recency_rows(self.role_minutes_samples[role])
                baseline_weight = sum(row["weight"] for row in baseline_rows)
                baseline = (sum(row["actual"] * row["weight"] for row in baseline_rows) / baseline_weight
                            if baseline_weight else None)
                self.role_minutes_baseline_cache[baseline_key] = (baseline, baseline_weight)
            baseline, baseline_weight = self.role_minutes_baseline_cache[baseline_key]
            minutes_context = {
                "role_minutes_history": recency_rows(role_player_samples)[-ROLE_LOOKBACK:],
                "overall_minutes_history": [
                    {"actual": value, "opportunity": 1.0,
                     "weight": 0.5 ** (max(0, (cutoff.date() - when.date()).days) / RECENCY_HALF_LIFE_DAYS)}
                    for when, _, value in overall_samples
                    if (cutoff.date() - when.date()).days <= RECENCY_WINDOW_DAYS
                ],
                "role_minutes_baseline": baseline,
                "role_minutes_baseline_games": baseline_weight,
                "as_of": cutoff.isoformat(),
            }
        return {"role": role_info, "role_prior": prior, "minutes_context": minutes_context}


def run(archive, games_path):
    games = json.loads(Path(games_path).read_text())["games"]
    forecasts = _rows(archive)
    by_key = defaultdict(dict)
    for row in forecasts:
        by_key[(row["event_id"], row["player_id"], row["market"])][row["model_version"]] = row

    targets = []
    skipped = 0
    for (event_id, pid, market), versions in by_key.items():
        v2 = next((v for k, v in versions.items()
                   if str(k).startswith("opportunity-rate-v2:")
                   or (market == "3PM" and str(k).startswith("rolling-mean-v1:"))), None)
        if v2 is None:
            continue
        game = games.get(str(event_id))
        if not isinstance(game, dict):
            skipped += 1
            continue
        players = [p for p in game.get("players", [])
                   if isinstance(p, dict) and str(p.get("athlete_id")) == str(pid)
                   and p.get("dnp") is not True]
        if not players:
            skipped += 1
            continue
        tags = [p.get("starter") for p in players]
        if not tags or any(type(tag) is not bool for tag in tags) or len(set(tags)) != 1:
            skipped += 1
            continue
        actual, actual_minutes = _market_values("nba", market, players)
        if actual is None or not math.isclose(float(actual), float(v2["actual_stat"]), abs_tol=1e-9):
            skipped += 1
            continue
        target_time = game.get("date_utc") or v2.get("event_start")
        if not target_time or _event_time(target_time) is None:
            skipped += 1
            continue
        targets.append(( _event_time(target_time), str(event_id), str(pid), market,
                         "Starter" if tags[0] else "Bench", v2, actual, actual_minutes))

    targets.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    index = _WalkForwardIndex(games)
    grouped = defaultdict(lambda: {
        "v2": [], "v3": [], "actual": [], "events": set(), "abs_diffs": []
    })
    activation = defaultdict(Counter)
    decomposition = defaultdict(list)
    prior_audit = defaultdict(lambda: defaultdict(list))

    for target_time, event_id, pid, market, role_label, v2, actual, actual_minutes in targets:
        start = target_time.isoformat()
        index.advance(start)
        history = index.player_history(pid, market)
        if market == "3PM":
            # Preserve the existing rolling-mean v2 path exactly; this market
            # does not use the role index or require an additional history gate.
            v3 = float(v2["projected_value"])
            metadata = {"prior_source": "pooled_3pm", "fallback_reason": "pooled_3pm"}
        else:
            opp_window, eff_window, shrinkage = SELECTIONS[market]
            if len(history) < 3:
                skipped += 1
                continue
            role_context = index.role_context(pid, market, start)
            result = project_opportunity_rate_v3(
                market, history[-eff_window:], history[-opp_window:],
                games={}, player_id=pid, before_event_time=start,
                pooled_prior_efficiency=index.league_prior(market),
                shrinkage_strength=shrinkage, role_context=role_context,
            )
            if not result.get("ok"):
                skipped += 1
                continue
            v3 = float(result["projected_value"])
            metadata = result["role_metadata"]

            audit_v2 = _minutes_rate_decomposition(
                v2.get("projected_value"), v2.get("projected_opportunity"),
                actual, actual_minutes,
            )
            audit_v3 = _minutes_rate_decomposition(
                v3, result.get("projected_opportunity"), actual, actual_minutes,
            )
            if audit_v2 is not None and audit_v3 is not None:
                decomposition[(market, role_label)].append({
                    "event_id": event_id,
                    **{f"v2_{key}": value for key, value in audit_v2.items()},
                    **{f"v3_{key}": value for key, value in audit_v3.items()},
                })

            prior_values = {
                "pooled_prior": index.league_prior(market),
                "starter_prior": None,
                "bench_prior": None,
            }
            for prior_role in ("starter", "bench"):
                prior_actual, prior_opportunity, _ = index.role_totals[(prior_role, market)]
                if prior_opportunity > 0:
                    prior_values[f"{prior_role}_prior"] = prior_actual / prior_opportunity
            for key, value in prior_values.items():
                if value is not None:
                    prior_audit[(market, role_label)][key].append(float(value))

            weight = _prior_weight(
                result.get("shrinkage_strength"),
                result.get("total_historical_opportunity"),
                result.get("prior_efficiency"),
            )
            if weight is not None:
                prior_audit[(market, role_label)]["prior_weight"].append(weight)

        source = metadata.get("prior_source", "unknown")
        reason = metadata.get("fallback_reason")
        activation[(market, role_label)][reason or source] += 1
        bucket = grouped[(market, role_label)]
        bucket["abs_diffs"].append(abs(v3 - float(v2["projected_value"])))
        bucket["v2"].append(float(actual) - float(v2["projected_value"]))
        bucket["v3"].append(float(actual) - v3)
        bucket["actual"].append(float(actual))
        bucket["events"].add(event_id)

    output = []
    for (market, role), values in sorted(grouped.items()):
        def metrics(errors):
            mae = sum(abs(error) for error in errors) / len(errors)
            rmse = math.sqrt(sum(error * error for error in errors) / len(errors))
            mean_actual = sum(values["actual"]) / len(values["actual"])
            return (sum(errors) / len(errors), mae, rmse,
                    mae / mean_actual * 100 if mean_actual else None)
        v2_metrics, v3_metrics = metrics(values["v2"]), metrics(values["v3"])
        output.append({
            "market": market, "role": role, "events": len(values["events"]),
            "forecasts": len(values["actual"]), "v2": v2_metrics, "v3": v3_metrics,
            "mean_abs_projection_diff": sum(values["abs_diffs"]) / len(values["abs_diffs"]),
        })

    decomposition_rows = []
    for (market, role), values in sorted(decomposition.items()):
        def avg(key):
            return sum(row[key] for row in values) / len(values)
        decomposition_rows.append({
            "market": market, "role": role,
            "events": len({row["event_id"] for row in values}),
            "forecasts": len(values),
            "v2_minutes_bias": avg("v2_minutes_bias"),
            "v2_minutes_mae": avg("v2_minutes_abs_error"),
            "v2_rate_bias": avg("v2_rate_bias"),
            "v3_minutes_bias": avg("v3_minutes_bias"),
            "v3_minutes_mae": avg("v3_minutes_abs_error"),
            "v3_rate_bias": avg("v3_rate_bias"),
            "v2_projected_minutes": avg("v2_projected_minutes"),
            "v3_projected_minutes": avg("v3_projected_minutes"),
            "mean_actual_minutes": avg("v2_actual_minutes"),
            "v2_projected_rate": avg("v2_projected_rate"),
            "v3_projected_rate": avg("v3_projected_rate"),
            "mean_actual_rate": avg("v2_actual_rate"),
        })

    prior_audit_rows = []
    for (market, role), metrics in sorted(prior_audit.items()):
        row = {"market": market, "role": role}
        for key in ("pooled_prior", "starter_prior", "bench_prior", "prior_weight"):
            values = metrics.get(key, [])
            row[key] = sum(values) / len(values) if values else None
            row[f"{key}_n"] = len(values)
        prior_audit_rows.append(row)

    source_counts, reason_counts = Counter(), Counter()
    for counts in activation.values():
        for name, count in counts.items():
            if name in {"starter_prior", "bench_prior"}:
                source_counts[name] += count
            else:
                reason_counts[name] += count
    date_values = [str(game.get("date_utc", ""))[:10] for game in games.values()
                   if isinstance(game, dict) and game.get("date_utc")]
    tagged_games = sum(1 for game in games.values() if isinstance(game, dict) and any(
        isinstance(player, dict) and player.get("dnp") is not True
        and type(player.get("starter")) is bool for player in game.get("players", [])))
    tagged_player_rows = sum(1 for game in games.values() if isinstance(game, dict)
        for player in game.get("players", []) if isinstance(player, dict)
        and player.get("dnp") is not True and type(player.get("starter")) is bool)
    coverage = {
        "total_games": len(games), "tagged_games": tagged_games,
        "tagged_player_rows": tagged_player_rows,
        "date_min": min(date_values) if date_values else "N/A",
        "date_max": max(date_values) if date_values else "N/A",
    }
    evaluated = sum(source_counts.values()) + sum(reason_counts.values())
    return {
        "rows": output, "skipped": skipped, "read_only": True, "coverage": coverage,
        "source_counts": dict(source_counts), "reason_counts": dict(reason_counts),
        "evaluated_v3_rows": evaluated,
        "activation_by_market_role": [
            {"market": market, "role": role, "counts": dict(counts)}
            for (market, role), counts in sorted(activation.items())
        ],
        "bias_decomposition": decomposition_rows,
        "prior_audit": prior_audit_rows,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--games", type=Path, required=True)
    parser.add_argument("--markdown", type=Path)
    args = parser.parse_args()
    report = run(args.archive, args.games)
    lines = [
        "## opportunity-rate-v2 vs v3 — NBA point-in-time backtest", "",
        "| Market | Role | Events | Forecasts | v2 Bias | v3 Bias | v2 MAE | v3 MAE | v2 RMSE | v3 RMSE | v2 Rel % | v3 Rel % | Mean Abs Delta |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    fmt = lambda value: "N/A" if value is None else f"{value:.2f}"
    for row in report["rows"]:
        v2, v3 = row["v2"], row["v3"]
        lines.append(
            f'| {row["market"]} | {row["role"]} | {row["events"]} | {row["forecasts"]} | '
            f'{fmt(v2[0])} | {fmt(v3[0])} | {fmt(v2[1])} | {fmt(v3[1])} | '
            f'{fmt(v2[2])} | {fmt(v3[2])} | {fmt(v2[3])} | {fmt(v3[3])} | '
            f'{fmt(row["mean_abs_projection_diff"])} |'
        )
    lines += [
        "", "## Minutes vs. rate bias decomposition", "",
        "| Market | Role | Events | Rows | v2 Min Bias | v2 Min MAE | v2 Rate Bias | v3 Min Bias | v3 Min MAE | v3 Rate Bias | v2 Proj Min | v3 Proj Min | Actual Min |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in report["bias_decomposition"]:
        lines.append(
            f'| {row["market"]} | {row["role"]} | {row["events"]} | {row["forecasts"]} | '
            f'{fmt(row["v2_minutes_bias"])} | {fmt(row["v2_minutes_mae"])} | {fmt(row["v2_rate_bias"])} | '
            f'{fmt(row["v3_minutes_bias"])} | {fmt(row["v3_minutes_mae"])} | {fmt(row["v3_rate_bias"])} | '
            f'{fmt(row["v2_projected_minutes"])} | {fmt(row["v3_projected_minutes"])} | {fmt(row["mean_actual_minutes"])} |'
        )
    lines += [
        "", "Minutes Effect + Rate Effect equals the observed actual-minus-v2 projection bias (symmetric two-factor decomposition).", "",
        "## Prior / shrinkage audit", "",
        "| Market | Actual Role | Rows | Mean Pooled Prior | Mean Starter Prior | Mean Bench Prior | Avg Prior Weight |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for row in report["prior_audit"]:
        weight = "N/A" if row["prior_weight"] is None else f'{row["prior_weight"] * 100:.1f}%'
        lines.append(
            f'| {row["market"]} | {row["role"]} | {row["prior_weight_n"]} | '
            f'{fmt(row["pooled_prior"])} | {fmt(row["starter_prior"])} | '
            f'{fmt(row["bench_prior"])} | {weight} |'
        )
    coverage = report["coverage"]
    lines += [
        "", "## Starter-tag coverage", "",
        "| NBA games | Games with ≥1 boolean starter tag | Boolean-tagged player rows | Date range |",
        "|---:|---:|---:|---|",
        f'| {coverage["total_games"]} | {coverage["tagged_games"]} | {coverage["tagged_player_rows"]} | {coverage["date_min"]} to {coverage["date_max"]} |',
        "", "## v3 activation / fallback telemetry", "",
        f'Evaluated v3 rows: **{report["evaluated_v3_rows"]}**', "",
        "| Activation / fallback reason | Rows | % evaluated |", "|---|---:|---:|",
    ]
    all_counts = {**report["source_counts"], **report["reason_counts"]}
    for name, count in sorted(all_counts.items()):
        pct = 100 * count / report["evaluated_v3_rows"] if report["evaluated_v3_rows"] else 0
        lines.append(f"| {name} | {count} | {pct:.1f}% |")
    lines += [
        "", "## Activation by market / actual role", "",
        "| Market | Role | starter_prior | bench_prior | Fallback / pooled |",
        "|---|---|---:|---:|---|",
    ]
    for row in report["activation_by_market_role"]:
        counts = row["counts"]
        other = ", ".join(f"{key}: {value}" for key, value in sorted(counts.items())
                          if key not in {"starter_prior", "bench_prior"}) or "—"
        lines.append(
            f'| {row["market"]} | {row["role"]} | {counts.get("starter_prior", 0)} | '
            f'{counts.get("bench_prior", 0)} | {other} |'
        )
    lines += [
        "", f'Skipped / ineligible forecast rows: {report["skipped"]}', "",
        "_Read-only archive access; role evidence and role priors use only games dated before the target date._",
    ]
    rendered = "\n".join(lines) + "\n"
    print(rendered)
    if args.markdown:
        args.markdown.write_text(rendered)


if __name__ == "__main__":
    main()
