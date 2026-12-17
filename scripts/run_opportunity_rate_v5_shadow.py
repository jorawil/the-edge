"""Build prospective v5 revisions from a read-only v4 shadow archive; grade v5 only."""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections import defaultdict
from math import isfinite
from contextlib import closing
from pathlib import Path

from betting_model.forecast_archive import archive_forecast, connect
from betting_model.opportunity_rate_v3 import EASTERN
from betting_model.opportunity_rate_v4 import MODEL_VERSION as PARENT_VERSION

MODEL_VERSION = "opportunity-rate-v5-shadow"

from scripts.collect_nba_pregame_lineups import slate_date
from scripts.generate_pregame_forecasts import _aware_time, _utc_now
from scripts.grade_forecast_archive import grade
from scripts.run_opportunity_rate_v3_pregame_shadow import latest_lineups


def _read_only(path):
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _payload(record):
    try:
        value = json.loads(record["payload_json"])
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _parents(path, lineups, day, as_of):
    if not path.exists() or not lineups:
        return {}
    grouped = defaultdict(list)
    with closing(_read_only(path)) as conn:
        for event in lineups:
            capture = lineups[event][0]["captured_at_utc"]
            for row in conn.execute("""
                SELECT *
                FROM forecast_snapshots
                WHERE sport = 'nba' AND model_version = ? AND event_id = ?
                  AND market IN ('PTS','REB','AST','PRA')
                  AND julianday(projection_at) <= julianday(?)
                  AND julianday(event_start) > julianday(?)
                  AND json_extract(payload_json, '$.lineup_captured_at') = ?
                ORDER BY julianday(projection_at) DESC, snapshot_id
            """, (PARENT_VERSION, event, as_of.isoformat(), as_of.isoformat(), capture)):
                parent = dict(row)
                start = _aware_time(parent["event_start"])
                revision_at = _aware_time(parent["projection_at"])
                capture_time = _aware_time(capture)
                if (start and revision_at and capture_time
                        and start.astimezone(EASTERN).date() == day
                        and capture_time <= revision_at < start):
                    grouped[event].append(parent)
    return grouped


def _check_archive(path):
    if path.exists():
        with closing(_read_only(path)) as conn:
            if conn.execute("""
                SELECT 1 FROM forecast_snapshots
                WHERE sport != 'nba' OR model_version != ? LIMIT 1
            """, (MODEL_VERSION,)).fetchone():
                raise ValueError("expected a dedicated NBA opportunity-rate-v5-shadow archive")


def _assert_distinct(archive, *inputs):
    for path in inputs:
        if (archive.resolve() == path.resolve()
                or (archive.exists() and path.exists() and archive.samefile(path))):
            raise ValueError("v5 archive must not be a source archive")


def _save(path, start, snapshots):
    if not snapshots or _utc_now() >= start:
        return 0
    count = 0
    with closing(connect(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS v5_shadow_parent_key
            ON forecast_snapshots (json_extract(payload_json, '$.v4_snapshot_id'))
            WHERE model_version = 'opportunity-rate-v5-shadow'
        """)
        for snapshot in snapshots:
            parent_id = snapshot["v4_snapshot_id"]
            if conn.execute("""
                SELECT 1 FROM forecast_snapshots
                WHERE model_version = 'opportunity-rate-v5-shadow'
                  AND json_extract(payload_json, '$.v4_snapshot_id') = ?
            """, (parent_id,)).fetchone():
                continue
            result = archive_forecast(snapshot, path, _connection=conn)
            if result.get("reason") == "event has started or finished":
                raise TipoffPassed
            if not result["ok"]:
                raise ValueError(f"v5 shadow snapshot rejected: {result['reason']}")
            count += 1
        if _utc_now() >= start:
            raise TipoffPassed
    return count


class TipoffPassed(Exception):
    """Roll back an event batch when the cutoff passes during a write."""


def minutes_penalty(minutes, *, back_to_back, starter, blowout,
                    b2b_penalty=.05, blowout_penalty=.06, max_penalty=.10):
    """Apply both qualifying reductions additively, never over 10%."""
    b2b = b2b_penalty if back_to_back and minutes is not None and minutes >= 30 else 0
    risk = blowout_penalty if starter and blowout else 0
    return min(.10, max_penalty, b2b + risk)


def _snapshots(rows, entries, context, projection_at, penalties):
    from scripts.nba_context import team_key

    lineup = {(row["team_abbr"], str(row["espn_athlete_id"])): row for row in entries}
    # v4 can legitimately cover only one team in an otherwise verified matchup.
    teams = {team for row in rows for team in (row["team"], row["opponent"]) if team}
    if len(teams) != 2:
        return []
    players = defaultdict(dict)
    for row in rows:
        key = row["team"], str(row["player_id"])
        entry = lineup.get(key)
        if (entry is None or row["opponent"] not in teams - {row["team"]}
                or entry["injury_status"] == "OUT" or entry["expected_role"] == "out"):
            continue
        players[key].setdefault(row["market"], row)

    output = []
    for (team, pid), markets in players.items():
        representative = next((markets[m] for m in ("PTS", "PRA", "REB", "AST")
                               if m in markets and markets[m]["projected_opportunity"] is not None), None)
        minutes = representative["projected_opportunity"] if representative else None
        entry = lineup[(team, pid)]
        b2b = team_key(team) in context.get("b2b_teams", ())
        expected = entry["expected_role"]
        if expected not in {"starter", "bench"}:
            meta = _payload(representative).get("role_metadata") if representative else None
            expected = (meta or {}).get("pregame_expected_role") or (meta or {}).get("role")
        starter = expected == "starter"
        blowout = bool(context.get("blowout", False))
        penalty = minutes_penalty(minutes, back_to_back=b2b, starter=starter, blowout=blowout,
                                  **penalties)
        scale = 1 - penalty
        for market, parent in markets.items():
            payload = _payload(parent)
            opportunity = parent["projected_opportunity"]
            effective = parent["effective_opportunity"]
            output.append({
                **{key: parent[key] for key in ("sport", "event_id", "event_start", "player_id",
                                                "player_name", "team", "opponent", "market",
                                                "n_history", "n_opportunity")},
                "projected_value": parent["projected_value"] * scale,
                "projected_opportunity": opportunity * scale if opportunity is not None else None,
                "projected_efficiency": parent["projected_efficiency"],
                "effective_opportunity_after_shrinkage": effective * scale if effective is not None else None,
                "calibrated": False,
                "model_version": MODEL_VERSION,
                "projection_at": projection_at.isoformat(),
                "projection_input_at": projection_at.isoformat(),
                "projection_input_source": "Read-only v4 pregame revision and pre-tip NBA game context",
                "source": "NBA v5 minutes risk shadow over v4",
                "warnings": ["Shadow point forecast; no calibrated probability or market-side recommendation."],
                "lineup_captured_at": entry["captured_at_utc"],
                "role_metadata": payload.get("role_metadata"),
                "v4_snapshot_id": parent["snapshot_id"],
                "v4_projection_at": parent["projection_at"],
                "v4_projected_value": parent["projected_value"],
                "v5_adjustments": {"minutes_penalty": penalty, "back_to_back": b2b,
                                   "starter": starter, "blowout": blowout},
            })
    return output


def generate(context_root, archive, v4_archive, lineup_archive, day, **penalties):
    from scripts.nba_context import game_context

    _assert_distinct(archive, v4_archive, lineup_archive)
    _check_archive(archive)
    as_of = _utc_now()
    lineups = latest_lineups(lineup_archive, day, as_of)
    parents = _parents(v4_archive, lineups, day, as_of)
    if not parents:
        return {}
    context = game_context(context_root, day, as_of=as_of)
    counts = {}
    for event, rows in parents.items():
        start = _aware_time(rows[0]["event_start"])
        if any(_aware_time(row["event_start"]) != start for row in rows):
            continue
        entries = lineups[event]
        if any(_aware_time(entry["tipoff_utc"]) != start for entry in entries):
            continue
        projection_at = _utc_now()
        if projection_at >= start:
            continue
        snapshots = _snapshots(rows, entries, context.get(event, {}), projection_at, penalties)
        try:
            count = _save(archive, start, snapshots)
        except TipoffPassed:
            continue
        if count:
            counts[event] = count
    return counts


def _penalty_arg(value):
    try:
        penalty = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("penalty must be a fraction in [0, 1]") from exc
    if not isfinite(penalty) or not 0 <= penalty <= 1:
        raise argparse.ArgumentTypeError("penalty must be a fraction in [0, 1]")
    return penalty


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--v4-archive", type=Path)
    parser.add_argument("--context-root", type=Path, help="historical-data checkout; defaults to data-root parent")
    parser.add_argument("--b2b-penalty", type=_penalty_arg, default=.05)
    parser.add_argument("--blowout-penalty", type=_penalty_arg, default=.06)
    parser.add_argument("--max-penalty", type=_penalty_arg, default=.10, help="fraction; hard-capped at .10")
    parser.add_argument("--lineups", type=Path)
    parser.add_argument("--date", help="Eastern slate date; defaults to today")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--grade-only", action="store_true")
    mode.add_argument("--skip-grade", action="store_true", help="Save current pregame forecasts without grading older games")
    args = parser.parse_args(argv)
    if args.grade_only:
        _check_archive(args.archive)
    else:
        if args.v4_archive is None or args.lineups is None:
            parser.error("--v4-archive and --lineups are required to generate v5")
        day = slate_date(_utc_now(), args.date)
        generated = generate(
            args.context_root or args.data_root.parent, args.archive, args.v4_archive, args.lineups, day,
            b2b_penalty=args.b2b_penalty, blowout_penalty=args.blowout_penalty,
            max_penalty=args.max_penalty,
        )
        print(f"NBA v5 shadow · {day} ET · {sum(generated.values())} forecasts across {len(generated)} events")
    if not args.skip_grade and args.archive.exists():
        counts = grade(args.archive, args.data_root)
        print(f"NBA v5 shadow grading · {counts['graded']} final, {counts['void_dnp']} DNP")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
