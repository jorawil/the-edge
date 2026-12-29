"""Generate pregame NBA/NFL point forecasts from ESPN schedule, rosters, and prior box scores.

No sportsbook prices are fetched. Forecasts are written to the immutable
forecast-only archive and remain uncalibrated.
"""
from __future__ import annotations

import argparse
import json
import math
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from betting_model.features import build_history_index
from betting_model.forecast_archive import archive_forecasts, archive_stats
from betting_model.projection_engine import project_nba, project_nfl, project_rolling_mean
from betting_model.nfl_projection_context import (
    RB_MARKETS, UNAVAILABLE, active_depth, recent_rb_opportunity, recent_offensive_appearances,
    reconcile_receiving_yards, status_key, starting_qb_id,
)

EASTERN = ZoneInfo("America/New_York")

ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports"
SPORT_PATHS = {"nba": "basketball/nba", "nfl": "football/nfl"}
SELECTION_VERSION = "walk-forward-separate-window-selection-2026-11-23"
NFL_PASS_MIN_ATTEMPTS = 15
# (method, opportunity lookback, efficiency lookback, shrinkage strength)
# Selected on validation; held-out event-cluster bootstrap compared with rolling mean.
MARKET_SELECTIONS = {
    "nba": {
        "PTS": ("opportunity_rate", 5, 20, 5.0),
        "REB": ("opportunity_rate", 5, 20, 20.0),
        "AST": ("opportunity_rate", 5, 20, 0.0),
        "3PM": ("rolling_mean", 20, 20, 0.0),
        "PRA": ("opportunity_rate", 5, 20, 5.0),
    },
    "nfl": {
        "PASS_YDS": ("opportunity_rate", 20, 20, 20.0),
        "REC": ("opportunity_rate", 20, 20, 20.0),
        "REC_YDS": ("opportunity_rate", 20, 20, 20.0),
        "RUSH_YDS": ("opportunity_rate", 5, 5, 20.0),
    },
}


def fetch_json(url: str, *, attempts: int = 3) -> dict[str, Any]:
    last_error = "request failed"
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.loads(response.read())
            if not isinstance(payload, dict):
                raise ValueError("ESPN response is not a JSON object")
            return payload
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code != 429:
                raise RuntimeError(f"ESPN returned non-retryable HTTP {exc.code}: {exc.reason}") from exc
            last_error = f"HTTP {exc.code}: {exc.reason}"
            if attempt + 1 < attempts:
                time.sleep(attempt + 1)
        except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError) as exc:
            last_error = str(exc)
            if attempt + 1 < attempts:
                time.sleep(attempt + 1)
    raise RuntimeError(f"ESPN request failed: {last_error}")


def _season_type_id(event: dict[str, Any]) -> int | None:
    season = event.get("season") or {}
    value = season.get("type")
    if isinstance(value, dict):
        value = value.get("id")
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _aware_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def upcoming_events(sport: str, *, start_day: date, days: int) -> tuple[list[dict[str, Any]], list[str]]:
    events: dict[str, dict[str, Any]] = {}
    errors = []
    for offset in range(days):
        day = start_day + timedelta(days=offset)
        url = f"{ESPN_BASE}/{SPORT_PATHS[sport]}/scoreboard?dates={day:%Y%m%d}&limit=500"
        try:
            payload = fetch_json(url)
        except Exception as exc:
            errors.append(f"scoreboard {day.isoformat()}: {exc}")
            continue
        for event in payload.get("events") or []:
            if isinstance(event, dict) and event.get("id"):
                events[str(event["id"])] = event

    now = datetime.now(timezone.utc)
    output = []
    for event_id, event in events.items():
        if _season_type_id(event) != 2:
            continue
        start = _aware_time(event.get("date"))
        if start is None or start <= now:
            continue
        competitions = event.get("competitions") or []
        if not competitions:
            continue
        competitors = competitions[0].get("competitors") or []
        home = next((item for item in competitors if item.get("homeAway") == "home"), None)
        away = next((item for item in competitors if item.get("homeAway") == "away"), None)
        if not home or not away:
            continue
        home_team, away_team = home.get("team") or {}, away.get("team") or {}
        if not home_team.get("id") or not away_team.get("id"):
            continue
        output.append({
            "event_id": event_id,
            "event_start": start.isoformat(),
            "home_team_id": str(home_team["id"]),
            "away_team_id": str(away_team["id"]),
            "home_team": home_team.get("abbreviation") or home_team.get("displayName"),
            "away_team": away_team.get("abbreviation") or away_team.get("displayName"),
            "home_team_name": home_team.get("displayName") or home_team.get("name") or home_team.get("abbreviation"),
            "away_team_name": away_team.get("displayName") or away_team.get("name") or away_team.get("abbreviation"),
        })
    output.sort(key=lambda row: (row["event_start"], row["event_id"]))
    return output, errors


def _walk_roster(node: Any, found: dict[str, dict[str, Any]]) -> None:
    if isinstance(node, list):
        for item in node:
            _walk_roster(item, found)
        return
    if not isinstance(node, dict):
        return
    player_id = node.get("id")
    name = node.get("displayName") or node.get("fullName") or node.get("name")
    if player_id is not None and name:
        position = node.get("position")
        if isinstance(position, dict):
            position = position.get("abbreviation") or position.get("name")
        found[str(player_id)] = {
            "player_id": str(player_id),
            "player_name": str(name),
            "position": str(position) if position else None,
            "roster_status": (node.get("status") or {}).get("name")
            if isinstance(node.get("status"), dict) else node.get("status"),
        }
    for key in ("athletes", "items", "players", "entries"):
        if key in node:
            _walk_roster(node[key], found)


def team_roster(sport: str, team_id: str) -> list[dict[str, Any]]:
    url = f"{ESPN_BASE}/{SPORT_PATHS[sport]}/teams/{team_id}/roster"
    payload = fetch_json(url)
    found: dict[str, dict[str, Any]] = {}
    _walk_roster(payload.get("athletes") or payload.get("players") or payload, found)
    return [found[key] for key in sorted(found)]


def _load_games(sport: str, root: Path) -> tuple[dict[str, Any], str | None]:
    path = Path(root) / sport / "games.json"
    if not path.exists():
        raise FileNotFoundError(f"missing historical data file: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    games = payload.get("games") if isinstance(payload, dict) else None
    if not isinstance(games, dict):
        raise ValueError(f"invalid historical data shape: {path}")
    updated = payload.get("updated")
    if updated and _aware_time(updated) is None:
        raise ValueError(f"historical data updated timestamp is invalid: {path}")
    return games, updated


def nfl_depth_chart(team):
    # Use the same verified ESPN depth order as the phone report. Both
    # python -m scripts... and python scripts/... entrypoints are supported.
    try:
        from scripts.export_daily_reports import _nfl_depth_chart
    except ModuleNotFoundError as exc:
        if exc.name != "scripts":
            raise
        from export_daily_reports import _nfl_depth_chart
    return _nfl_depth_chart(team)


def _saved_nfl_exclusions(path, event, team, now):
    start = _aware_time(event["event_start"])
    if (start is None or now >= start
            or start.astimezone(EASTERN).date() != now.astimezone(EASTERN).date()):
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(data, dict) or data.get("slate_date_et") != start.astimezone(EASTERN).date().isoformat():
        return set()
    events = data.get("events")
    teams = events.get(event["event_id"]) if isinstance(events, dict) else None
    ids = teams.get(team) if isinstance(teams, dict) else None
    return {str(pid) for pid in ids} if isinstance(ids, list) else set()


def generate(
    sport: str,
    *,
    data_root: Path,
    archive_path: Path,
    days: int = 7,
    start_day: date | None = None,
    nfl_inactives: Path | None = None,
    nfl_slate_date: date | None = None,
) -> dict[str, Any]:
    if sport not in SPORT_PATHS:
        raise ValueError(f"unsupported sport: {sport}")
    if days < 1 or days > 14:
        raise ValueError("days must be between 1 and 14")
    games, data_updated = _load_games(sport, data_root)
    first_day = start_day or datetime.now(timezone.utc).date()
    if sport == "nfl" and nfl_slate_date is not None:
        # The ET slate can straddle UTC midnight. Filter explicitly after
        # fetching both dates so no next-day forecast is regenerated.
        events, errors = upcoming_events(sport, start_day=nfl_slate_date, days=2)
        events = [event for event in events if (start := _aware_time(event["event_start"])) is not None
                  and start.astimezone(EASTERN).date() == nfl_slate_date]
    else:
        events, errors = upcoming_events(sport, start_day=first_day, days=days)
    inactive_path = nfl_inactives or Path(data_root).parent / "forecasts" / "nfl_pregame_inactives.json"
    depth_cache = {}
    roster_cache: dict[str, list[dict[str, Any]]] = {}
    counts = Counter()
    by_market = Counter()
    snapshots_to_archive: list[dict[str, Any]] = []
    # Freeze the historical cutoff before any roster/API work. This is
    # conservative: no observation arriving later in this run can leak in.
    history_cutoff_text = _utc_now().isoformat()
    source = f"ESPN schedule/roster and historical box scores; {SELECTION_VERSION}"
    history_index = build_history_index(
        games, sport=sport, markets=tuple(MARKET_SELECTIONS[sport]),
        before_event_time=history_cutoff_text, data_updated_at=data_updated,
        data_updated_source=f"historical-data/data/{sport}/games.json updated",
    )

    appearances = recent_offensive_appearances(games, history_cutoff_text) if sport == "nfl" else {}
    for event in events:
        event_start = event["event_start"]
        if data_updated and _aware_time(data_updated) and _aware_time(data_updated) > _aware_time(event_start):
            errors.append(f'{event["event_id"]}: historical data update is after event start')
            counts["event_skipped_input_after_start"] += 1
            continue
        teams = [
            (event["home_team_id"], event["home_team"], event["away_team"]),
            (event["away_team_id"], event["away_team"], event["home_team"]),
        ]
        for team_id, team, opponent in teams:
            if team_id not in roster_cache:
                try:
                    roster_cache[team_id] = team_roster(sport, team_id)
                except Exception as exc:
                    roster_cache[team_id] = []
                    errors.append(f"roster {sport} team {team_id}: {exc}")
            team_start_index = len(snapshots_to_archive)
            depth = {}
            excluded = set()
            if sport == "nfl":
                if team not in depth_cache:
                    depth_cache[team] = nfl_depth_chart(team)
                chart = depth_cache[team]
                excluded = _saved_nfl_exclusions(inactive_path, event, team, _utc_now())
                excluded |= {pid for pid, (_, _, status) in chart.items()
                             if status_key(status) in UNAVAILABLE}
                excluded |= {player["player_id"] for player in roster_cache[team_id]
                             if status_key(player.get("roster_status")) in UNAVAILABLE}
                depth = active_depth(chart, excluded)
                context_at = _utc_now().isoformat()
            for player in roster_cache[team_id]:
                if player["player_id"] in excluded:
                    continue
                role = depth.get(player["player_id"], (player.get("position"), None, ""))[0]
                for market, (method, opportunity_window, efficiency_window, shrinkage) in MARKET_SELECTIONS[sport].items():
                    history_all = history_index["histories"].get(
                        (player["player_id"], market), []
                    )
                    # Relief appearances should not set a starting QB's
                    # attempt volume or individual passing efficiency. Filter
                    # before both windows so older full games can still fill
                    # the sample. Keep the league-wide rate prior unchanged.
                    if sport == "nfl" and market == "PASS_YDS":
                        history_all = [
                            row for row in history_all
                            if row["opportunity"] >= NFL_PASS_MIN_ATTEMPTS
                        ]
                    efficiency_history = history_all[-efficiency_window:]
                    opportunity_history = history_all[-opportunity_window:]
                    if len(efficiency_history) < 3 or len(opportunity_history) < 3:
                        counts["insufficient_history"] += 1
                        continue
                    history_result = {
                        "history": history_all,
                        "n_history": len(history_all),
                        "projection_input_at": history_index["projection_input_at"],
                        "projection_input_source": history_index["projection_input_source"],
                    }
                    context = {
                        "projection_at": history_cutoff_text,
                        "projection_input_at": history_result["projection_input_at"],
                        "data_sources": [
                            f"ESPN historical-data/data/{sport}/games.json",
                            "ESPN public schedule and roster",
                        ],
                    }
                    if method == "rolling_mean":
                        result = project_rolling_mean(market, efficiency_history, context)
                        model_version = (
                            f"rolling-mean-v1:{sport}:{market}:w{efficiency_window}:{SELECTION_VERSION}"
                        )
                    else:
                        prior = history_index["league_priors"][market].get("prior_efficiency")
                        result_context = {**context, "prior_efficiency": prior}
                        engine = project_nba if sport == "nba" else project_nfl
                        result = engine(
                            market, efficiency_history, result_context,
                            shrinkage_strength=shrinkage,
                            opportunity_history=opportunity_history,
                        )
                        model_version = (
                            f"opportunity-rate-v2:{sport}:{market}:o{opportunity_window}:"
                            f"e{efficiency_window}:k{shrinkage:g}:{SELECTION_VERSION}"
                        )
                    if not result.get("ok"):
                        counts[result.get("reason") or "projection_failed"] += 1
                        continue
                    if sport == "nfl" and role in {"RB", "HB", "FB"} and market in RB_MARKETS:
                        recent = recent_rb_opportunity(
                            market, opportunity_history,
                            appearances.get((player["player_id"], team), []),
                        )
                        if recent is not None:
                            result["projected_opportunity"] = recent
                            result["projected_value"] = recent * result["projected_efficiency"]
                            result["warnings"].append("NFL RB opportunity weighted 90% to last two appearances")
                    # API/roster work and projection calculation can cross
                    # kickoff. Timestamp only after the calculation and never
                    # archive a snapshot if the event has started in the meantime.
                    projection_time = _utc_now()
                    event_start_time = _aware_time(event_start)
                    if event_start_time is None or projection_time >= event_start_time:
                        counts["event_started_during_projection"] += 1
                        continue
                    projection_at = projection_time.isoformat()
                    warnings = list(result.get("warnings") or [])
                    if sport == "nfl" and market == "PASS_YDS":
                        warnings.append("NFL passing history requires at least 15 pass attempts per game")
                    warnings.extend([
                        ("NFL availability and depth applied where verified; opponent and game script not adjusted"
                         if sport == "nfl" else
                         "injuries, confirmed starters, teammate availability, opponent, and game script are not adjusted"),
                        "point forecast only; no calibrated probability distribution or betting recommendation",
                    ])
                    snapshot = {
                        "sport": sport,
                        "event_id": event["event_id"],
                        "event_start": event_start,
                        "player_id": player["player_id"],
                        "player_name": player["player_name"],
                        "team": team,
                        "opponent": opponent,
                        "home_team_name": event.get("home_team_name"),
                        "away_team_name": event.get("away_team_name"),
                        "market": market,
                        "projected_value": result["projected_value"],
                        "projected_opportunity": result.get("projected_opportunity"),
                        "projected_efficiency": result.get("projected_efficiency"),
                        "n_history": result["n_history"],
                        "n_efficiency_history": result.get("n_efficiency_history", result["n_history"]),
                        "n_opportunity": result["n_opportunity"],
                        "opportunity_window_games": opportunity_window,
                        "efficiency_window_games": efficiency_window,
                        "effective_opportunity_after_shrinkage": result.get("effective_opportunity_after_shrinkage"),
                        "sigma": result.get("sigma"),
                        "distribution": result.get("distribution"),
                        "calibrated": result.get("calibrated") is True,
                        "model_version": model_version,
                        "projection_at": projection_at,
                        "projection_input_at": (context_at if sport == "nfl" else history_result["projection_input_at"]),
                        "projection_input_source": (f"{history_result.get('projection_input_source')}; current NFL depth/availability check"
                                                    if sport == "nfl" else history_result.get("projection_input_source")),
                        "source": source,
                        "warnings": warnings,
                    }
                    snapshots_to_archive.append(snapshot)
            if sport == "nfl":
                team_rows = snapshots_to_archive[team_start_index:]
                qb_id = starting_qb_id(depth)
                qb_available = any(r["player_id"] == qb_id and r["market"] == "PASS_YDS"
                                   and r["projected_value"] > 0 for r in team_rows)
                repaired = reconcile_receiving_yards(team_rows, depth)
                # Archive one coherent timestamp for all team rows after the
                # reconciliation so RUSH+REC and grading use the same revision.
                revised_at = _utc_now()
                start = _aware_time(event_start)
                if start is None or revised_at >= start:
                    counts["event_started_during_projection"] += len(team_rows)
                    del snapshots_to_archive[team_start_index:]
                else:
                    for row in team_rows:
                        row["projection_at"] = revised_at.isoformat()
                        row["nfl_team_revision"] = revised_at.isoformat()
                        row["nfl_active_qb_id"] = qb_id
                        row["nfl_qb_projection_available"] = qb_available
                        row["nfl_receiving_scaled"] = repaired

    batch = archive_forecasts(snapshots_to_archive, archive_path)
    for snapshot, saved in zip(snapshots_to_archive, batch["results"]):
        if saved.get("ok"):
            counts["archived"] += 1
            by_market[snapshot["market"]] += 1
        elif saved.get("reason") == "duplicate forecast snapshot":
            counts["duplicates"] += 1
        else:
            counts["archive_rejected"] += 1
            errors.append(
                f'{snapshot["event_id"]}/{snapshot["player_id"]}/{snapshot["market"]}: '
                f'{saved.get("reason")}'
            )

    # Export only snapshots that were successfully archived in this run.
    # Keep the immutable archive as the source of truth; this is a convenient
    # report view, not a second source of record.
    forecast_rows = []
    for snapshot, saved in zip(snapshots_to_archive, batch["results"]):
        if not saved.get("ok"):
            continue
        forecast_rows.append({
            "event_id": snapshot["event_id"],
            "event_start": snapshot["event_start"],
            "player_id": snapshot["player_id"],
            "player_name": snapshot["player_name"],
            "team": snapshot["team"],
            "opponent": snapshot["opponent"],
            "home_team_name": snapshot.get("home_team_name"),
            "away_team_name": snapshot.get("away_team_name"),
            "market": snapshot["market"],
            "projected_value": snapshot["projected_value"],
            "projected_opportunity": snapshot.get("projected_opportunity"),
            "projected_efficiency": snapshot.get("projected_efficiency"),
            "n_history": snapshot["n_history"],
            "n_efficiency_history": snapshot.get("n_efficiency_history", snapshot["n_history"]),
            "n_opportunity": snapshot["n_opportunity"],
            "opportunity_window_games": snapshot.get("opportunity_window_games"),
            "efficiency_window_games": snapshot.get("efficiency_window_games"),
            "model_version": snapshot["model_version"],
            "projection_at": snapshot["projection_at"],
            "projection_input_at": snapshot.get("projection_input_at"),
            "calibrated": snapshot["calibrated"],
            "warnings": snapshot["warnings"],
        })
    forecast_rows.sort(key=lambda row: (
        row["event_start"], row["team"], row["player_name"], row["market"]
    ))

    archive_summary = archive_stats(archive_path)
    return {
        "ok": True,
        "sport": sport,
        "days_ahead": days,
        "events_found": len(events),
        "players_in_rosters": sum(len(rows) for rows in roster_cache.values()),
        "forecasts_archived": counts["archived"],
        "forecast_rows": len(forecast_rows),
        "forecasts": forecast_rows,
        "duplicates": counts["duplicates"],
        "skipped": {key: value for key, value in counts.items()
                    if key not in {"archived", "duplicates"}},
        "forecasts_by_market": dict(sorted(by_market.items())),
        "errors": errors,
        "archive_path": str(archive_path),
        "archive_storage_format": "gzip-compressed on historical-data branch; SQLite at runtime",
        "archive_summary": archive_summary,
        "model_selection_version": SELECTION_VERSION,
        "history_index": {
            "eligible_events": history_index["eligible_events"],
            "player_market_histories": history_index["player_market_histories"],
            "markets": list(MARKET_SELECTIONS[sport]),
            "projection_input_at": history_index["projection_input_at"],
        },
        "odds_api_calls": 0,
        "calibration_claimed": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sport", choices=("nba", "nfl", "both"), required=True)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--start-date", type=date.fromisoformat)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--nfl-inactives", type=Path)
    parser.add_argument("--nfl-slate-date", type=date.fromisoformat)
    args = parser.parse_args(argv)
    sports = ("nba", "nfl") if args.sport == "both" else (args.sport,)
    results = []
    for sport in sports:
        results.append(generate(
            sport, data_root=args.data_root, archive_path=args.archive,
            days=args.days, start_day=args.start_date,
            nfl_inactives=args.nfl_inactives, nfl_slate_date=args.nfl_slate_date,
        ))
    report = {"ok": all(row.get("ok") for row in results), "results": results}
    rendered = json.dumps(report, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
