"""Build prospective v4 revisions from a read-only v3 pregame archive; grade v4 only."""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

from betting_model.forecast_archive import archive_forecast, connect
from betting_model.opportunity_rate_v3 import EASTERN, PREGAME_MODEL_VERSION
from betting_model.opportunity_rate_v4 import MODEL_VERSION, PriorContext, adjusted_values

from scripts.collect_nba_pregame_lineups import slate_date
from scripts.generate_pregame_forecasts import _aware_time, _load_games, _utc_now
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
            """, (PREGAME_MODEL_VERSION, event, as_of.isoformat(), as_of.isoformat(), capture)):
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
                raise ValueError("expected a dedicated NBA opportunity-rate-v4 archive")


def _assert_distinct(archive, *inputs):
    for path in inputs:
        if (archive.resolve() == path.resolve()
                or (archive.exists() and path.exists() and archive.samefile(path))):
            raise ValueError("v4 archive must not be a source archive")


def _save(path, start, snapshots):
    if not snapshots or _utc_now() >= start:
        return 0
    count = 0
    with closing(connect(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS v4_shadow_parent_key
            ON forecast_snapshots (json_extract(payload_json, '$.v3_snapshot_id'))
            WHERE model_version = 'opportunity-rate-v4'
        """)
        for snapshot in snapshots:
            parent_id = snapshot["v3_snapshot_id"]
            if conn.execute("""
                SELECT 1 FROM forecast_snapshots
                WHERE model_version = 'opportunity-rate-v4'
                  AND json_extract(payload_json, '$.v3_snapshot_id') = ?
            """, (parent_id,)).fetchone():
                continue
            result = archive_forecast(snapshot, path, _connection=conn)
            if result.get("reason") == "event has started or finished":
                raise TipoffPassed
            if not result["ok"]:
                raise ValueError(f"v4 shadow snapshot rejected: {result['reason']}")
            count += 1
        if _utc_now() >= start:
            raise TipoffPassed
    return count


class TipoffPassed(Exception):
    """Roll back an event batch when the cutoff passes during a write."""


def _snapshots(rows, entries, context, projection_at):
    lineup = {(row["team_abbr"], str(row["espn_athlete_id"])): row for row in entries}
    # A valid pre-tip capture can cover just one team. The v3 parent stores
    # both schedule teams; the exact capture still controls player eligibility.
    teams = {team for row in rows for team in (row["team"], row["opponent"]) if team}
    if len(teams) != 2:
        return []
    players = defaultdict(dict)
    for row in rows:
        key = row["team"], str(row["player_id"])
        entry = lineup.get(key)
        if entry is None or row["opponent"] not in teams - {row["team"]}:
            continue
        if entry["injury_status"] == "OUT" or entry["expected_role"] == "out":
            continue
        # Rows are newest-first within a single lineup revision.
        players[key].setdefault(row["market"], row)

    returning = {team: context.returning_stars(team, entries) for team in teams}
    matchup = {team: context.matchup(team) for team in teams}
    output = []
    for (team, pid), markets in players.items():
        costar, star = context.costar(team, pid, returning[team])
        opponent = next(iter(teams - {team}))
        baselines = {market: parent["projected_value"] for market, parent in markets.items()}
        values = adjusted_values(baselines, matchup[opponent], costar)
        for market, value in values.items():
            parent = markets[market]
            parent_at = _aware_time(parent["projection_at"])
            if parent_at is None:
                continue
            payload = _payload(parent)
            input_at = max(parent_at, context.latest_retrieved_at or parent_at)
            opportunity = parent["projected_opportunity"]
            output.append({
                **{key: parent[key] for key in ("sport", "event_id", "event_start", "player_id",
                                                "player_name", "team", "opponent", "market",
                                                "n_history", "n_opportunity")},
                "projected_value": value,
                "projected_opportunity": opportunity,
                "projected_efficiency": value / opportunity if opportunity else None,
                "effective_opportunity_after_shrinkage": parent["effective_opportunity"],
                "calibrated": False,
                "model_version": MODEL_VERSION,
                "projection_at": projection_at.isoformat(),
                "projection_input_at": input_at.isoformat(),
                "projection_input_source": "Read-only v3 pregame revision and prior ESPN NBA boxes",
                "source": "NBA v4 matchup and co-star shadow over v3 pregame",
                "warnings": ["Shadow point forecast; no calibrated probability or market-side recommendation."],
                "lineup_captured_at": lineup[(team, pid)]["captured_at_utc"],
                "role_metadata": payload.get("role_metadata"),
                "v3_snapshot_id": parent["snapshot_id"],
                "v3_projection_at": parent["projection_at"],
                "v3_projected_value": parent["projected_value"],
                "v4_adjustments": {
                    "opponent_multipliers": matchup[opponent],
                    "costar_multipliers": costar,
                    "returning_costar_id": star,
                },
            })
    return output


def generate(data_root, archive, v3_archive, lineup_archive, day):
    _assert_distinct(archive, v3_archive, lineup_archive)
    _check_archive(archive)
    as_of = _utc_now()
    lineups = latest_lineups(lineup_archive, day, as_of)
    parents = _parents(v3_archive, lineups, day, as_of)
    if not parents:
        return {}
    games, updated = _load_games("nba", data_root)
    if updated and (updated_at := _aware_time(updated)) and updated_at > as_of:
        raise ValueError("historical data update is after v4 forecast cutoff")
    contexts, counts = {}, {}
    for event, rows in parents.items():
        start = _aware_time(rows[0]["event_start"])
        if any(_aware_time(row["event_start"]) != start for row in rows):
            continue
        # Match the lineup's tip time, not just event ID, after a reschedule.
        entries = lineups[event]
        if any(_aware_time(entry["tipoff_utc"]) != start for entry in entries):
            continue
        cutoff = (start.date(), start.astimezone(EASTERN).date())
        if cutoff not in contexts:
            contexts[cutoff] = PriorContext(games, start, as_of)
        projection_at = _utc_now()
        if projection_at >= start:
            continue
        snapshots = _snapshots(rows, entries, contexts[cutoff], projection_at)
        try:
            count = _save(archive, start, snapshots)
        except TipoffPassed:
            continue
        if count:
            counts[event] = count
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--v3-archive", type=Path)
    parser.add_argument("--lineups", type=Path)
    parser.add_argument("--date", help="Eastern slate date; defaults to today")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--grade-only", action="store_true")
    mode.add_argument("--skip-grade", action="store_true", help="Save current pregame forecasts without grading older games")
    args = parser.parse_args(argv)
    if args.grade_only:
        _check_archive(args.archive)
    else:
        if args.v3_archive is None or args.lineups is None:
            parser.error("--v3-archive and --lineups are required to generate v4")
        day = slate_date(_utc_now(), args.date)
        generated = generate(args.data_root, args.archive, args.v3_archive, args.lineups, day)
        print(f"NBA v4 shadow · {day} ET · {sum(generated.values())} forecasts across {len(generated)} events")
    if not args.skip_grade and args.archive.exists():
        counts = grade(args.archive, args.data_root)
        print(f"NBA v4 shadow grading · {counts['graded']} final, {counts['void_dnp']} DNP")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
