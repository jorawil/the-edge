"""Summarize paired, graded NBA live v2 and prospective v3 shadow forecasts."""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from scripts.run_opportunity_rate_v3_shadow import MARKETS, MODEL_VERSION


def _paired_rows(live_archive, shadow_archive):
    if not live_archive.exists() or not shadow_archive.exists():
        return []
    with closing(sqlite3.connect(live_archive.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("ATTACH DATABASE ? AS shadow", (shadow_archive.resolve().as_uri() + "?mode=ro",))
        return conn.execute("""
            WITH live_final AS (
                SELECT s.*, r.actual_stat
                FROM main.forecast_snapshots s JOIN main.forecast_results r USING (snapshot_id)
                WHERE s.sport = 'nba' AND r.game_status = 'final'
                  AND r.actual_stat IS NOT NULL
                  AND (s.model_version = 'opportunity-rate-v2'
                       OR s.model_version LIKE 'opportunity-rate-v2:%'
                       OR (s.market = '3PM' AND (s.model_version = 'rolling-mean-v1'
                                               OR s.model_version LIKE 'rolling-mean-v1:%')))
                  AND NOT EXISTS (
                      SELECT 1 FROM main.forecast_results n WHERE n.supersedes_result_id = r.result_id
                  )
            ), ranked AS (
                SELECT s.event_id, s.player_id, s.market, r.actual_stat,
                       v2.actual_stat AS live_actual, v2.projected_value AS v2, s.projected_value AS v3,
                       ROW_NUMBER() OVER (
                           PARTITION BY s.event_id, s.player_id, s.market
                           ORDER BY julianday(s.projection_at) DESC, julianday(v2.projection_at) DESC,
                                    v2.archived_at DESC, v2.snapshot_id DESC
                       ) AS rn
                FROM shadow.forecast_snapshots s JOIN shadow.forecast_results r USING (snapshot_id)
                JOIN live_final v2 ON v2.event_id = s.event_id AND v2.player_id = s.player_id
                    AND v2.market = s.market AND date(v2.event_start) = date(s.event_start)
                    AND julianday(v2.projection_at) <= julianday(s.projection_at)
                WHERE s.sport = 'nba' AND s.model_version = ? AND r.game_status = 'final'
                  AND r.actual_stat IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM shadow.forecast_results n WHERE n.supersedes_result_id = r.result_id
                  )
            )
            SELECT * FROM ranked WHERE rn = 1
        """, (MODEL_VERSION,)).fetchall()


def _actual_roles(games, event_ids):
    roles = {}
    for event_id in event_ids:
        game = games.get(event_id)
        if not isinstance(game, dict):
            continue
        tags = defaultdict(set)
        for row in game.get("players") or []:
            if not isinstance(row, dict) or row.get("dnp") is True:
                continue
            tag = row.get("starter")
            tags[str(row.get("athlete_id"))].add(tag if type(tag) is bool else None)
        for player_id, values in tags.items():
            if values == {True}:
                roles[event_id, player_id] = "Starter"
            elif values == {False}:
                roles[event_id, player_id] = "Bench"
    return roles


def _metrics(rows, version):
    errors = [row["actual_stat"] - row[version] for row in rows]
    n = len(errors)
    mae = sum(map(abs, errors)) / n
    mean_actual = sum(row["actual_stat"] for row in rows) / n
    return (
        sum(errors) / n, mae, math.sqrt(sum(error ** 2 for error in errors) / n),
        100 * mae / mean_actual if mean_actual else None,
    )


def render(live_archive: Path, shadow_archive: Path, games_path: Path) -> str:
    lines = ["## NBA opportunity-rate-v3 shadow diagnostic", ""]
    if not live_archive.exists() or not shadow_archive.exists():
        return "\n".join(lines + ["Waiting for both the live and v3 shadow archives.", ""])
    rows = [row for row in _paired_rows(live_archive, shadow_archive) if row["market"] in MARKETS]
    if not rows:
        return "\n".join(lines + ["No matching graded pregame forecasts yet.", ""])

    games = json.loads(games_path.read_text(encoding="utf-8"))["games"]
    roles = _actual_roles(games, {row["event_id"] for row in rows})
    grouped = defaultdict(list)
    unmatched_actuals = unknown = 0
    for row in rows:
        if not math.isclose(row["actual_stat"], row["live_actual"], rel_tol=0, abs_tol=1e-9):
            unmatched_actuals += 1
            continue
        market = row["market"]
        grouped["Overall", market].append(row)
        role = roles.get((row["event_id"], row["player_id"]))
        if role:
            grouped[role, market].append(row)
        else:
            unknown += 1

    lines += [
        "Each cell shows **live v2 → shadow v3**. The live 3PM baseline is rolling mean.",
        "Each pair uses the latest graded live forecast available when v3 ran.",
        "Bias is actual minus projection. Rel MAE is MAE divided by mean actual.",
        f"Overall includes {unknown} pairs without a clear actual role. "
        f"Excluded {unmatched_actuals} pairs with differing graded actuals.", "",
    ]
    for role in ("Overall", "Starter", "Bench"):
        lines += [
            f"### {role}", "",
            "| Market | N | Bias | MAE | RMSE | Rel MAE % |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for market in ("PTS", "REB", "AST", "PRA", "3PM"):
            pairs = grouped[role, market]
            values = ["—"] * 4
            if pairs:
                values = [
                    f"{_format(v2)} → {_format(v3)}"
                    for v2, v3 in zip(_metrics(pairs, "v2"), _metrics(pairs, "v3"))
                ]
            lines.append(f"| {market} | {len(pairs)} | " + " | ".join(values) + " |")
        lines.append("")
    return "\n".join(lines)


def _format(value):
    return "—" if value is None else f"{value:.2f}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-archive", type=Path, required=True)
    parser.add_argument("--shadow-archive", type=Path, required=True)
    parser.add_argument("--games", type=Path, required=True)
    args = parser.parse_args()
    print(render(args.live_archive, args.shadow_archive, args.games))


if __name__ == "__main__":
    main()
