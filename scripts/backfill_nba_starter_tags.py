#!/usr/bin/env python3
"""Safely enrich missing NBA starter/DNP flags from ESPN summaries.

Only fills missing metadata on existing completed game/player rows. It never
replaces scores, dates, stats, or an existing boolean starter/DNP value.
"""
from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

BASE = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
DEFAULT_DATA_ROOT = Path("historical-data/data")


def _load_espn_parser():
    script = Path(__file__).resolve().with_name("backfill_espn.py")
    spec = importlib.util.spec_from_file_location("edge_backfill_espn", script)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load ESPN parser from {script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _game_date(game: dict[str, Any]) -> dt.date | None:
    value = game.get("date_utc") or game.get("date")
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return dt.date.fromisoformat(value[:10])
    except ValueError:
        return None


def _is_completed(game: dict[str, Any]) -> bool:
    status = str(game.get("status") or "").casefold()
    return "final" in status or "complete" in status


def _is_starter_complete(game: dict[str, Any]) -> bool:
    players = game.get("players")
    return isinstance(players, list) and bool(players) and all(
        isinstance(row, dict) and type(row.get("starter")) is bool
        for row in players
    )


def _index_source_players(parsed_players: list[dict[str, Any]]):
    indexed: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in parsed_players:
        athlete_id = row.get("athlete_id")
        if athlete_id in (None, ""):
            continue
        key = str(athlete_id)
        indexed[(key, str(row.get("team") or ""))].append(row)
        by_id[key].append(row)
    return indexed, by_id


def _consistent_bool(rows: list[dict[str, Any]], field: str) -> bool | None:
    values = [row.get(field) for row in rows]
    if not values or any(type(value) is not bool for value in values):
        return None
    return values[0] if len(set(values)) == 1 else None


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def run(
    data_root: Path,
    start_date: dt.date,
    *,
    fetcher: Callable[[str], dict[str, Any]] | None = None,
    dry_run: bool = False,
    delay_seconds: float = 0.25,
) -> dict[str, Any]:
    path = Path(data_root) / "nba" / "games.json"
    if not path.is_file():
        raise FileNotFoundError(f"NBA historical games file not found: {path}")
    original_text = path.read_text(encoding="utf-8")
    payload = json.loads(original_text)
    games = payload.get("games") if isinstance(payload, dict) else None
    if not isinstance(games, dict):
        raise ValueError(f"invalid NBA games file shape: {path}")

    espn = _load_espn_parser()
    fetch = fetcher or espn.get
    candidates = [
        (str(game_id), game)
        for game_id, game in games.items()
        if isinstance(game, dict)
        and _game_date(game) is not None
        and _game_date(game) >= start_date
        and _is_completed(game)
    ]
    already_tagged = sum(1 for _, game in candidates if _is_starter_complete(game))
    needs_work = [(game_id, game) for game_id, game in candidates
                  if not _is_starter_complete(game)]

    patched_games = 0
    failed_skipped = 0
    newly_tagged_rows = 0
    details: list[dict[str, Any]] = []
    for index, (game_id, game) in enumerate(needs_work):
        if index and delay_seconds:
            time.sleep(delay_seconds)
        try:
            summary = fetch(f"{BASE}/summary?event={game_id}")
            parsed_players, _teams = espn.parse_box(summary)
            source_index, source_by_id = _index_source_players(parsed_players)
            game_changed = False
            game_new_rows = 0
            for player in game.get("players") or []:
                if not isinstance(player, dict):
                    continue
                if type(player.get("starter")) is bool and type(player.get("dnp")) is bool:
                    continue
                athlete_id = player.get("athlete_id")
                if athlete_id in (None, ""):
                    continue
                key = str(athlete_id)
                team = str(player.get("team") or "")
                source_rows = source_index.get((key, team), []) if team else []
                if not source_rows:
                    source_rows = source_by_id.get(key, [])
                if not source_rows:
                    continue
                starter_value = _consistent_bool(source_rows, "starter")
                dnp_value = _consistent_bool(source_rows, "dnp")
                row_changed = False
                if player.get("starter") is None and starter_value is not None:
                    player["starter"] = starter_value
                    row_changed = True
                if ("dnp" not in player or player.get("dnp") is None) and dnp_value is not None:
                    player["dnp"] = dnp_value
                    row_changed = True
                if row_changed:
                    game_changed = True
                    game_new_rows += 1
            if game_changed:
                patched_games += 1
                newly_tagged_rows += game_new_rows
                details.append({"game_id": game_id, "status": "patched",
                                "newly_tagged_player_rows": game_new_rows})
            else:
                failed_skipped += 1
                details.append({"game_id": game_id, "status": "skipped_no_unambiguous_source_match"})
        except Exception as exc:
            failed_skipped += 1
            details.append({"game_id": game_id, "status": "failed", "error": str(exc)})

    if patched_games and not dry_run:
        _atomic_write(path, json.dumps(payload, indent=1) + "\n")

    report = {
        "start_date": start_date.isoformat(),
        "games_in_range": len(candidates),
        "already_tagged": already_tagged,
        "patched": patched_games,
        "failed_skipped": failed_skipped,
        "newly_tagged_player_rows": newly_tagged_rows,
        "dry_run": dry_run,
        "data_written": bool(patched_games and not dry_run),
        "details": details,
    }
    print(render_summary(report))
    return report


def render_summary(report: dict[str, Any]) -> str:
    rows = [
        ("Games in range", report["games_in_range"]),
        ("Already fully tagged", report["already_tagged"]),
        ("Patched", report["patched"]),
        ("Failed / skipped", report["failed_skipped"]),
        ("Player rows newly tagged", report["newly_tagged_player_rows"]),
    ]
    lines = [
        "## NBA Starter-Tag Backfill",
        "",
        f"**Start date:** {report['start_date']} · **Dry run:** "
        f"{'yes' if report['dry_run'] else 'no'}",
        "",
        "| Measure | Count |",
        "|:--|--:|",
    ]
    lines.extend(f"| {label} | {count} |" for label, count in rows)
    lines.extend(["", f"**Historical data written:** {'yes' if report['data_written'] else 'no'}"])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT,
                        help="root containing nba/games.json")
    parser.add_argument("--start-date", default="2026-10-01", help="inclusive YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="report changes without writing")
    parser.add_argument("--delay-seconds", type=float, default=0.25,
                        help="polite pause between ESPN summary requests")
    parser.add_argument("--report-json", type=Path, help="optional machine-readable report path")
    args = parser.parse_args(argv)
    try:
        start_date = dt.date.fromisoformat(args.start_date)
    except ValueError as exc:
        parser.error(f"invalid --start-date: {exc}")
    if args.delay_seconds < 0:
        parser.error("--delay-seconds cannot be negative")
    report = run(args.data_root, start_date, dry_run=args.dry_run,
                 delay_seconds=args.delay_seconds)
    if args.report_json:
        args.report_json.parent.mkdir(parents=True, exist_ok=True)
        args.report_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    # Individual source misses are reported in the summary but do not discard\n    # successful additive patches from the same run.\n    return 0


if __name__ == "__main__":
    raise SystemExit(main())
