"""Summarize paired, graded NBA live v2 and prospective v3 shadow forecasts."""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from betting_model.features import _minutes
from betting_model.opportunity_rate_v3 import PREGAME_MODEL_VERSION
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
                       date(s.event_start) AS event_date,
                       s.projected_opportunity AS v3_minutes, v2.projected_opportunity AS v2_minutes,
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


def _pregame_rows(shadow_archive):
    with closing(sqlite3.connect(shadow_archive.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'v3_pregame_revisions'").fetchone():
            return {}, 0
        latest = """
            SELECT b.* FROM v3_pregame_revisions b
            WHERE NOT EXISTS (
                SELECT 1 FROM v3_pregame_revisions newer WHERE newer.event_id = b.event_id
                  AND newer.lineup_captured_at > b.lineup_captured_at
            )
        """
        excluded = conn.execute(f"SELECT COALESCE(SUM(out_count), 0) FROM ({latest})").fetchone()[0]
        rows = conn.execute(f"""
            WITH latest AS ({latest})
            SELECT s.event_id, s.player_id, s.market, date(s.event_start) AS event_date,
                   s.projected_value AS pregame, s.projected_opportunity AS pregame_minutes,
                   r.actual_stat AS pregame_actual,
                   json_extract(s.payload_json, '$.role_metadata.is_role_flip') AS is_role_flip,
                   json_extract(s.payload_json, '$.role_metadata.pregame_expected_role') AS expected_role
            FROM latest b JOIN forecast_snapshots s ON s.event_id = b.event_id
              AND json_extract(s.payload_json, '$.lineup_captured_at') = b.lineup_captured_at
            JOIN forecast_results r USING (snapshot_id)
            WHERE s.sport = 'nba' AND s.model_version = ? AND r.game_status = 'final'
              AND r.actual_stat IS NOT NULL AND julianday(s.projection_at) < julianday(s.event_start)
              AND NOT EXISTS (
                SELECT 1 FROM forecast_results n WHERE n.supersedes_result_id = r.result_id
              )
        """, (PREGAME_MODEL_VERSION,)).fetchall()
    return {(row["event_id"], row["player_id"], row["market"], row["event_date"]): dict(row)
            for row in rows}, excluded


def _render_three_way(rows, shadow_archive, games, roles):
    evening, excluded = _pregame_rows(shadow_archive)
    lines = [
        "## Three-way comparison", "",
        "Each metric shows **morning v2 → morning v3 → latest pre-tip v3**.",
        f"**OUT exclusions in latest lineup revisions:** {excluded}", "",
    ]
    minutes = defaultdict(set)
    for event_id in {row["event_id"] for row in rows}:
        for player in games.get(event_id, {}).get("players") or []:
            if isinstance(player, dict) and player.get("dnp") is not True:
                minutes[event_id, str(player.get("athlete_id"))].add(
                    _minutes((player.get("stats") or {}).get("minutes"))
                )
    grouped = defaultdict(list)
    for row in rows:
        event_id, pid, market = row["event_id"], row["player_id"], row["market"]
        pregame = evening.get((event_id, pid, market, row["event_date"]))
        if pregame is None or any(
            not math.isclose(row["actual_stat"], actual, rel_tol=0, abs_tol=1e-9)
            for actual in (row["live_actual"], pregame["pregame_actual"])
        ):
            continue
        actual_minutes = minutes[event_id, pid]
        entry = {**dict(row), **pregame,
                 "actual_minutes": next(iter(actual_minutes)) if len(actual_minutes) == 1 else None}
        grouped["Overall", market].append(entry)
        if role := roles.get((event_id, pid)):
            grouped[role, market].append(entry)
        if pregame["is_role_flip"]:
            grouped["Role Flip", market].append(entry)
            if pregame["expected_role"] == "starter":
                grouped["Spot Starter", market].append(entry)

    if not grouped:
        return lines + ["No matching graded forecasts across all three versions yet.", ""]
    for group in ("Overall", "Starter", "Bench", "Role Flip", "Spot Starter"):
        lines += [
            f"### {group}", "",
            "| Market | N | Bias | MAE | RMSE | Minutes bias (N) |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for market in MARKETS:
            matches = grouped[group, market]
            if not matches:
                lines.append(f"| {market} | 0 | — | — | — | — |")
                continue
            versions = ("v2", "v3", "pregame")
            stats = list(zip(*(_metrics(matches, version)[:3] for version in versions)))
            minutes_rows = [row for row in matches if row["actual_minutes"] is not None
                            and all(row[f"{version}_minutes"] is not None for version in versions)]
            minutes_bias = tuple(
                sum(row["actual_minutes"] - row[f"{version}_minutes"] for row in minutes_rows)
                / len(minutes_rows) if minutes_rows else None for version in versions
            )
            metrics = [" → ".join(map(_format, values)) for values in (*stats, minutes_bias)]
            metrics[-1] += f" ({len(minutes_rows)})"
            lines.append(f"| {market} | {len(matches)} | " + " | ".join(metrics) + " |")
        lines.append("")
    return lines


def render(live_archive: Path, shadow_archive: Path, games_path: Path) -> str:
    lines = ["## NBA opportunity-rate-v3 shadow diagnostic", ""]
    if not live_archive.exists() or not shadow_archive.exists():
        return "\n".join(lines + ["Waiting for both the live and v3 shadow archives.", ""])
    rows = [row for row in _paired_rows(live_archive, shadow_archive) if row["market"] in MARKETS]
    if not rows:
        return "\n".join(lines + ["No matching graded pregame forecasts yet.", ""]
                         + _render_three_way([], shadow_archive, {}, {}))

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
    return "\n".join(lines + _render_three_way(rows, shadow_archive, games, roles))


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
