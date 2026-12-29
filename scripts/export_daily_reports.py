"""Export compact daily NBA and NFL mobile cheat sheets from forecast archives."""
from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
from statistics import mean
from urllib.error import URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

if __package__:
    from .collect_espn_game_lines import load_market_lines
    from .collect_propline_props import load_props
    from .prop_report_edges import MARKET_GAP, screen_edges
    from .game_line_grading import game_line_deltas, matched_market_line
    from .nba_context import context_from_rows, read_schedule_history, team_key
    from .nfl_stadium_weather import weather_observations_for_games
    from .nfl_weather_archive import capture_weather, load_weather, weather_adjusted_game
else:
    from collect_espn_game_lines import load_market_lines
    from collect_propline_props import load_props
    from prop_report_edges import MARKET_GAP, screen_edges
    from game_line_grading import game_line_deltas, matched_market_line
    from nba_context import context_from_rows, read_schedule_history, team_key
    from nfl_stadium_weather import weather_observations_for_games
    from nfl_weather_archive import capture_weather, load_weather, weather_adjusted_game

EASTERN = ZoneInfo("America/New_York")
NBA_MARKETS = ("PTS", "REB", "AST", "PRA")
MODEL_V2 = "opportunity-rate-v2"
MODEL_V3 = "opportunity-rate-v3"
MODEL_V3_PREGAME = "opportunity-rate-v3-pregame"
MODEL_V4 = "opportunity-rate-v4"
GAME_MODEL = "game-outcomes-v1"
MARKET_LEGEND = "Mkt: ESPN pregame home spread / total. Δ: + home/over, − away/under."


@contextmanager
def _open_archive(path: Path):
    """Open a compressed SQLite archive read-only, or yield None if absent."""
    if not path.is_file():
        yield None
        return
    with tempfile.TemporaryDirectory(prefix="edge-report-") as temp_dir:
        db_path = Path(temp_dir) / "archive.sqlite"
        with gzip.open(path, "rb") as source, db_path.open("wb") as target:
            target.write(source.read())
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
        finally:
            connection.close()


def _has_table(connection, table):
    return connection is not None and connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _rows(path, table):
    with _open_archive(path) as connection:
        if not _has_table(connection, table):
            return []
        return [dict(row) for row in connection.execute(f"SELECT * FROM {table}")]


def _parsed(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _event_day(row):
    start = _parsed(row.get("event_start") or row.get("scheduled_start_utc"))
    return start.astimezone(EASTERN).date() if start else None


def _latest(rows, keys, timestamp_keys):
    selected = {}
    for row in rows:
        key = tuple(row.get(field) for field in keys)
        stamp = tuple(str(row.get(field) or "") for field in timestamp_keys)
        if key not in selected or stamp > selected[key][0]:
            selected[key] = (stamp, row)
    return [item[1] for item in selected.values()]


def _forecast_rows(root, archive_name, sport, versions, start_day, end_day, *, keep_revisions=False):
    rows = _rows(root / "forecasts" / archive_name, "forecast_snapshots")
    selected = [
        row for row in rows
        if str(row.get("sport", "")).lower() == sport
        and any(row.get("model_version") == version or str(row.get("model_version", "")).startswith(version + ":")
                for version in versions)
        and (day := _event_day(row)) is not None
        and start_day <= day < end_day
    ]
    if keep_revisions:
        return selected
    return _latest(selected, ("event_id", "player_id", "market", "model_version"),
                   ("projection_at", "archived_at"))


def _game_rows(root, sport, start_day, end_day, *, pregame_as_of=None):
    rows = _rows(root / "forecasts" / "game_outcomes.sqlite.gz", "game_forecasts")
    selected = [
        row for row in rows
        if row.get("sport") == sport and row.get("model_version") == GAME_MODEL
        and (day := _event_day(row)) is not None and start_day <= day < end_day
    ]
    if pregame_as_of is not None:
        selected = [
            row for row in selected
            if (forecast_at := _parsed(row.get("forecast_timestamp"))) is not None
            and (start := _parsed(row.get("scheduled_start_utc"))) is not None
            and forecast_at < start and forecast_at <= pregame_as_of
            and ("input_cutoff_timestamp" not in row
                 or (cutoff := _parsed(row["input_cutoff_timestamp"])) is not None
                 and cutoff <= forecast_at)
        ]
    return _latest(selected, ("sport", "event_id"), ("forecast_timestamp",))


def _lineup_history(root, day, as_of):
    return _eligible_lineup_rows(
        _rows(root / "forecasts" / "nba_pregame_lineups.sqlite.gz", "snapshots"), day, as_of=as_of,
    )


def _eligible_lineup_rows(rows, day, *, as_of=None):
    return [
        row for row in rows if row.get("slate_date_et") == day.isoformat()
        and row.get("is_pregame") == 1 and row.get("source") in {"ESPN", "ESPN+NBA CDN"}
        and (_parsed(row.get("captured_at_utc")) is not None)
        and (_parsed(row.get("tipoff_utc")) is not None)
        and _parsed(row["captured_at_utc"]) < _parsed(row["tipoff_utc"])
        and (as_of is None or _parsed(row["captured_at_utc"]) <= as_of)
    ]


def _select_lineup_rows(rows, day, *, as_of=None):
    eligible = _eligible_lineup_rows(rows, day, as_of=as_of)
    def team_key(row):
        return row.get("espn_event_id"), row.get("team_abbr")

    def player_key(row):
        return row.get("espn_event_id"), str(row.get("espn_athlete_id"))

    latest_capture = {}
    for row in eligible:
        key, captured = team_key(row), _parsed(row["captured_at_utc"])
        if key not in latest_capture or captured > latest_capture[key]:
            latest_capture[key] = captured
    selected = {
        player_key(row): row for row in eligible
        if _parsed(row["captured_at_utc"]) == latest_capture[team_key(row)]
    }
    # A partial refresh or UNKNOWN observation does not clear a known OUT.
    # Carry forward only the exclusion, never stale starter/bench assignments.
    latest_availability = {}
    for row in eligible:
        if row.get("injury_status") not in {"ACTIVE", "OUT", "DOUBTFUL", "QUESTIONABLE", "DAY_TO_DAY", "PROBABLE"}:
            continue
        key, captured = player_key(row), _parsed(row["captured_at_utc"])
        previous = latest_availability.get(key)
        if previous is None or captured > previous[0]:
            latest_availability[key] = (captured, row)
    for key, (_, row) in latest_availability.items():
        if row.get("injury_status") == "OUT":
            selected[key] = row
    return selected


def _payload(row):
    try:
        value = json.loads(row.get("payload_json") or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _number(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _fmt(value):
    number = _number(value)
    return "—" if number is None else f"{number:.1f}".rstrip("0").rstrip(".")


def _fmt_spread(value):
    number = _number(value)
    return f"{number:+.1f}" if number is not None and number > 0 else _fmt(number)


def _market_cells(fair, markets, sport, as_of):
    market = matched_market_line(
        fair, markets.get((sport, str(fair.get("event_id")))), as_of=as_of,
    ) or {}
    spread, total = market.get("market_home_spread"), market.get("market_total")
    spread_delta, total_delta = game_line_deltas(fair, market)

    def quote(value, *, signed=False):
        if value is None:
            return "N/A"
        value = round(value, 1)
        return f"{value:+.1f}" if signed and value else f"{value or 0:.1f}"

    def pair(first, second, *, sign_second=False):
        if first is None and second is None:
            return "N/A"
        return f"{quote(first, signed=True)} / {quote(second, signed=sign_second)}"

    return pair(spread, total), pair(spread_delta, total_delta, sign_second=True)


def _nba_pa(values):
    points, assists = values.get("PTS"), values.get("AST")
    return "—" if points is None or assists is None else f"{points + assists:.1f}"


def _cell(value):
    return " ".join(str(value or "—").split()).replace("|", r"\|")


def _table(lines, headers, rows):
    lines.extend(["| " + " | ".join(headers) + " |",
                  "| " + " | ".join("---" for _ in headers) + " |"])
    for row in rows:
        lines.append("| " + " | ".join(_cell(value) for value in row) + " |")


def _sum_prop(values, first, second):
    first, second = _number(values.get(first)), _number(values.get(second))
    return round(first + second, 9) if first is not None and second is not None else None


def _prop_game_spread(game, market_lines, league, as_of):
    market = matched_market_line(
        game, market_lines.get((league, str(game.get("event_id")))), as_of=as_of,
    ) or {}
    return market.get("market_home_spread")


def _top_prop_table(lines, root, league, players, as_of):
    rows, outliers = screen_edges(league, players, load_props(root), as_of)
    lines.extend(["", "## Top Edges", ""])
    if rows:
        lines.extend(["Edge = cushion ÷ side-specific threshold, not win probability. Similar strengths favor better archived prices.",
                      ("NBA cushion: Over ≥3.0 PRA/PA or ≥1.2 REB/AST; Under ≥2.0 PRA/PA or ≥0.7 REB/AST."
                       if league == "nba" else "NFL cushion ≥6 yards; PASS_YDS excluded."), ""])
        _table(lines, ["Player", "Team", "Prop", "Side", "Mkt (Book)", "Edge", "Cushion", "Flags"], rows)
    else:
        lines.append("No qualified pregame prop lines.")
    if outliers:
        lines.extend(["", f"⚠️ Quarantined Outliers ({len(outliers)}): {MARKET_GAP} or availability guardrail.", ""])
        # Keep every usage/workload-blocked candidate visible. Retain the
        # compact five-example cap only for ordinary market-gap outliers.
        blockers = [row for row in outliers if row[-1] != MARKET_GAP]
        market_gaps = [row for row in outliers if row[-1] == MARKET_GAP]
        _table(lines, ["Player", "Team", "Prop", "Proj", "Mkt (Book)", "Cushion", "Reason"],
               blockers + market_gaps[:5])
        if len(market_gaps) > 5:
            lines.append(f"… {len(market_gaps) - 5} more quarantined.")


def _game_label(row):
    away = row.get("away_team") or row.get("away") or "Away"
    home = row.get("home_team") or row.get("home") or "Home"
    return f"{away} @ {home}"


def _read_nba_player_baselines(root, day):
    """Recent five prior appearances for display minutes and STAR OUT baselines."""
    path = root / "data" / "nba" / "games.json"
    if not path.is_file():
        return {}, {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, {}
    games = payload.get("games", {})
    games = list(games.values()) if isinstance(games, dict) else games if isinstance(games, list) else []
    per_player = defaultdict(list)
    for game in games:
        when = _parsed(game.get("date_utc") or game.get("date") or game.get("start"))
        if when is None or when.astimezone(EASTERN).date() >= day:
            continue
        for player in game.get("players") or []:
            if not isinstance(player, dict) or player.get("dnp") is True:
                continue
            stats = player.get("stats") or {}
            raw = stats.get("minutes") or player.get("minutes")
            if isinstance(raw, str) and ":" in raw:
                parts = raw.split(":")
                minutes = _number(parts[0])
                seconds = _number(parts[1]) if len(parts) > 1 else 0
                minutes = minutes + seconds / 60 if minutes is not None and seconds is not None else None
            else:
                minutes = _number(raw)
            if minutes is not None and isfinite(minutes) and minutes > 0 and player.get("athlete_id") is not None:
                components = [_number(stats.get(key)) for key in ("points", "rebounds", "assists")]
                pra = sum(components) if all(v is not None and isfinite(v) and v >= 0 for v in components) else None
                per_player[str(player["athlete_id"])].append((when, minutes, pra))
    minutes_by_player, pra_by_player = {}, {}
    for player_id, values in per_player.items():
        recent = sorted(values, key=lambda row: row[0])[-5:]
        minutes_by_player[player_id] = mean(minutes for _, minutes, _ in recent)
        valid_pra = [pra for _, _, pra in recent if pra is not None]
        if valid_pra:
            pra_by_player[player_id] = mean(valid_pra)
    return minutes_by_player, pra_by_player


def _nba_star_out_teams(lineups, events, v2_map, morning_map, minutes_by_player, pra_by_player, as_of):
    """Match only verified current-event OUTs to pregame or historical baselines."""
    blocked = set()
    for (event_id, pid), lineup in lineups.items():
        if lineup.get("injury_status") != "OUT":
            continue
        event = events.get(event_id, {})
        start = _parsed(event.get("scheduled_start_utc") or event.get("event_start"))
        team = team_key(lineup.get("team_abbr"))
        event_teams = {team_key(event.get(field)) for field in ("home_team", "away_team", "team", "opponent")}
        if (not team or team not in event_teams or start is None or start <= as_of
                or start != _parsed(lineup.get("tipoff_utc"))):
            continue
        minutes = [minutes_by_player.get(pid)]
        pra = [pra_by_player.get(pid)]
        for forecasts in (v2_map, morning_map):
            for market in ("PTS", "PRA"):
                row = forecasts.get((event_id, pid, market))
                if (not row or team_key(row.get("team")) != team
                        or _parsed(row.get("event_start")) != start):
                    continue
                projection_at = _parsed(row.get("projection_at"))
                archived_at = _parsed(row.get("archived_at"))
                if (projection_at is None or projection_at > as_of or projection_at >= start
                        or (archived_at is not None and (archived_at > as_of or archived_at >= start))):
                    continue
                minutes.extend((_number(_payload(row).get("projected_minutes")),
                                _number(row.get("projected_opportunity"))))
                if market == "PRA":
                    pra.append(_number(row.get("projected_value")))
        if (any(value is not None and isfinite(value) and value >= 28 for value in minutes)
                or any(value is not None and isfinite(value) and value >= 20 for value in pra)):
            blocked.add((event_id, team))
    return blocked


def _nba_matched_v4(root, day, pregame_rows, lineups, history, as_of):
    """Choose the newest exact pre-tip pair per player, not the newest lineup alone.

    Every retained child must have its real v3 parent and source lineup row.
    Older coherent revisions are labeled; if roles or availability changed,
    the affected game's Top Edges are withheld until the next coherent pair.
    """
    try:
        rows = _forecast_rows(
            root, "opportunity_rate_v4_shadow.sqlite.gz", "nba", {MODEL_V4},
            day, day + timedelta(days=1), keep_revisions=True,
        )
    except (OSError, EOFError, sqlite3.Error):
        return {}, {}, {}, True

    def key(row):
        return row.get("event_id"), str(row.get("player_id")), row.get("market")

    # Use the real snapshot ID where present; legacy rows can match exact time.
    parents = defaultdict(list)
    for parent in pregame_rows:
        parents[(key(parent), _parsed(parent.get("projection_at")))].append(parent)
    lineup_by_capture = {
        (row.get("espn_event_id"), str(row.get("espn_athlete_id")),
         _parsed(row.get("captured_at_utc"))): row for row in history
    }
    candidates = defaultdict(dict)
    for child in rows:
        k = key(child)
        meta = _payload(child)
        start = _parsed(child.get("event_start"))
        projected_at = _parsed(child.get("projection_at"))
        parent_at = _parsed(meta.get("v3_projection_at"))
        capture = _parsed(meta.get("lineup_captured_at"))
        if (k[2] not in NBA_MARKETS or not all((start, projected_at, parent_at, capture))
                or not capture <= parent_at <= projected_at < start
                or projected_at > as_of or start.astimezone(EASTERN).date() != day
                or (child.get("archived_at") and
                    (not (archived := _parsed(child["archived_at"])) or archived >= start or archived > as_of))):
            continue
        potential = [
            p for p in parents.get((k, parent_at), [])
            if (not p.get("snapshot_id") or meta.get("v3_snapshot_id") == p["snapshot_id"])
            and _parsed(p.get("event_start")) == start
            and p.get("team") == child.get("team")
            and (not p.get("archived_at") or
                 ((parent_archived := _parsed(p["archived_at"])) is not None
                  and parent_archived < start and parent_archived <= as_of))
            and (not _payload(p).get("lineup_captured_at")
                 or _parsed(_payload(p)["lineup_captured_at"]) == capture)
        ]
        if len(potential) != 1:
            continue
        source = lineup_by_capture.get((*k[:2], capture))
        if (source is None or source.get("injury_status") == "OUT"
                or source.get("expected_role") == "out"
                or source.get("team_abbr") != child.get("team")
                or _parsed(source.get("tipoff_utc")) != start):
            continue
        value = _number(child.get("projected_value"))
        if value is not None:
            # v4 writes a shared projection timestamp for its event batch.
            # Do not create synthetic PA/PRA from different revisions.
            candidates[k[:2], capture, projected_at][k] = (value, potential[0])

    latest = {}
    for (player, capture, projected_at), markets in candidates.items():
        stamp = (capture, projected_at)
        if player not in latest or stamp > latest[player][0]:
            latest[player] = stamp, markets

    latest_capture = {}
    for (event, _), row in lineups.items():
        capture = _parsed(row.get("captured_at_utc"))
        if capture is not None and (event not in latest_capture or capture > latest_capture[event]):
            latest_capture[event] = capture

    # Compare the full selected matchup, not just the player with a quote.
    # New/missing members, injuries, or starter/bench changes all matter.
    def signature(event, selected):
        return {
            pid: (row.get("team_abbr"), row.get("injury_status"), row.get("expected_role"))
            for (eid, pid), row in selected.items() if eid == event
        }

    baseline_cache = {}
    def material_change(event, capture):
        if (event, capture) not in baseline_cache:
            before = _select_lineup_rows(
                [r for r in history if r.get("espn_event_id") == event], day, as_of=capture,
            )
            baseline_cache[event, capture] = signature(event, before) != signature(event, lineups)
        return baseline_cache[event, capture]

    values, matched_parents, stale_events = {}, {}, {}
    for (event, pid), ((capture, projected_at), markets) in latest.items():
        # A newly OUT player is removed by the current lineup independently.
        if lineups.get((event, pid), {}).get("injury_status") == "OUT":
            continue
        newer = latest_capture.get(event)
        if newer is not None and capture < newer:
            prior = stale_events.get(event)
            changed = material_change(event, capture)
            stale_events[event] = (min(projected_at, prior[0]) if prior else projected_at,
                                   newer, changed or bool(prior and prior[2]))
        for k, (value, parent) in markets.items():
            values[k] = value
            matched_parents[k] = parent
    return values, matched_parents, stale_events, False


def _nba_context_label(row, context):
    flags = []
    if context.get("b2b_teams"):
        flags.append("B2B: " + "/".join(sorted(context["b2b_teams"])))
    if context.get("blowout"):
        flags.append("BLOWOUT")
    if context.get("check_news"):
        flags.append("⚠️ CHECK NEWS")
    return " · ".join([_game_label(row), *flags])


def _nba_game_line_edges(lines, fair_rows, markets, context, as_of):
    """Highlight comparable pre-tip lines only, not flagged CHECK NEWS games."""
    rows = []
    for fair in sorted(fair_rows, key=_event_sort):
        event_id = str(fair.get("event_id"))
        start = _parsed(fair.get("scheduled_start_utc"))
        projected = _parsed(fair.get("forecast_timestamp"))
        cutoff = _parsed(fair.get("input_cutoff_timestamp"))
        if (context.get(event_id, {}).get("check_news") or start is None or start <= as_of
                or projected is None or projected > as_of or projected >= start
                or ("input_cutoff_timestamp" in fair and (cutoff is None or cutoff > projected))):
            continue
        market = matched_market_line(fair, markets.get(("nba", event_id)), as_of=as_of)
        if not market:
            continue
        ats, total = game_line_deltas(fair, market)
        if ats is not None and abs(ats) >= 2.0 - 1e-9:
            team = fair.get("home_team") if ats > 0 else fair.get("away_team")
            line = market["market_home_spread"] * (1 if ats > 0 else -1)
            rows.append((_game_label(fair), "ATS", f"{team} {line:+.1f}" if line else f"{team} PK",
                         f"{ats:+.1f}"))
        if total is not None and abs(total) >= 2.0 - 1e-9:
            side = "Over" if total > 0 else "Under"
            rows.append((_game_label(fair), "O/U", f"{side} {market['market_total']:.1f}", f"{total:+.1f}"))
    lines.extend(["", "## NBA Game Line Edges", "",
                  "|Δ| ≥2.0; upcoming games only, excluding ⚠️ CHECK NEWS. Δ: + home/over, − away/under.", ""])
    if rows:
        _table(lines, ["Game", "Market", "Lean (Mkt)", "Δ"], rows)
    else:
        lines.append("No qualified pregame game lines.")


def _nba_report(root, day, generated_at, *, v4_refresh_failed=False):
    today_end = day + timedelta(days=1)
    v2 = _forecast_rows(root, "forecast_archive.sqlite.gz", "nba", {MODEL_V2}, day, today_end)
    v3_history = _forecast_rows(
        root, "opportunity_rate_v3_shadow.sqlite.gz", "nba",
        {MODEL_V3, MODEL_V3_PREGAME}, day, today_end, keep_revisions=True,
    )
    v3_rows = _latest(v3_history, ("event_id", "player_id", "market", "model_version"),
                      ("projection_at", "archived_at"))
    lines_by_game = _game_rows(root, "nba", day, today_end)
    market_lines = load_market_lines(root)
    context = context_from_rows(lines_by_game, market_lines,
                                read_schedule_history(root, generated_at), day, generated_at)
    lineup_history = _lineup_history(root, day, generated_at)
    lineups = _select_lineup_rows(lineup_history, day, as_of=generated_at)
    minutes_by_player, pra_by_player = _read_nba_player_baselines(root, day)

    v2_map, morning_map, pregame_map = {}, {}, {}
    for row in v2:
        v2_map[(row.get("event_id"), str(row.get("player_id")), row.get("market"))] = row
    for row in v3_rows:
        key = (row.get("event_id"), str(row.get("player_id")), row.get("market"))
        target = pregame_map if row.get("model_version") == MODEL_V3_PREGAME else morning_map
        target[key] = row

    v4_map, matched_parents, stale_events, v4_archive_error = _nba_matched_v4(
        root, day, [r for r in v3_history if r.get("model_version") == MODEL_V3_PREGAME],
        lineups, lineup_history, generated_at,
    )
    # Display the minutes/role-flip metadata belonging to the retained model,
    # while current availability and expected role still come from lineups.
    pregame_map.update(matched_parents)

    events = {}
    for row in [*lines_by_game, *v2, *v3_rows]:
        events.setdefault(row.get("event_id"), row)
    star_out_teams = _nba_star_out_teams(
        lineups, events, v2_map, morning_map, minutes_by_player, pra_by_player, generated_at,
    )
    by_player = defaultdict(dict)
    for row in [*v2, *v3_rows]:
        key = (row.get("event_id"), str(row.get("player_id")))
        by_player[key][row.get("market")] = row

    out_count = sum(1 for row in lineups.values() if row.get("injury_status") == "OUT")
    flips = set()
    player_rows = defaultdict(list)
    prop_players = []
    for (event_id, player_id), markets in by_player.items():
        lineup = lineups.get((event_id, player_id))
        if lineup and lineup.get("injury_status") == "OUT":
            continue
        payload_rows = list(markets.values())
        fallback_meta = {}
        for row in payload_rows:
            fallback_meta.update(_payload(row).get("role_metadata") or {})
        role = (lineup or {}).get("expected_role")
        if role not in {"starter", "bench"}:
            role = fallback_meta.get("pregame_expected_role") or fallback_meta.get("role")
        status = (lineup or {}).get("injury_status") or fallback_meta.get("pregame_availability_status") or "—"
        flip_meta = None
        v2_values, v4_values = {}, {}
        for market in NBA_MARKETS:
            key = (event_id, player_id, market)
            old = v2_map.get(key)
            v2_values[market] = _number(old.get("projected_value")) if old else None
            v4_values[market] = v4_map.get(key)
            # The pregame v3 parent still supplies the role-flip metadata.
            candidate = pregame_map.get(key)
            if flip_meta is None and candidate and _number(candidate.get("projected_value")) is not None:
                meta = _payload(candidate).get("role_metadata") or {}
                if meta.get("is_role_flip"):
                    flip_meta = meta
        is_flip = flip_meta is not None
        if is_flip:
            old_role = flip_meta.get("historical_role") or "?"
            new_role = flip_meta.get("pregame_expected_role") or role or "?"
            flips.add(f"{(lineup or {}).get('player_name') or next(iter(markets.values())).get('player_name') or player_id} ({old_role}→{new_role})")
        minute = None
        for candidate in [pregame_map.get((event_id, player_id, "PTS")),
                          morning_map.get((event_id, player_id, "PTS")),
                          v2_map.get((event_id, player_id, "PTS"))]:
            if candidate:
                payload = _payload(candidate)
                minute = _number(payload.get("projected_minutes"))
                if minute is None:
                    minute = _number(candidate.get("projected_opportunity"))
                if minute is not None:
                    break
        if minute is None:
            minute = minutes_by_player.get(player_id)
        is_starter = str(role or "").lower() == "starter"
        name = (lineup or {}).get("player_name") or next(
            (row.get("player_name") for row in markets.values() if row.get("player_name")), player_id
        )
        team = (lineup or {}).get("team_abbr") or next(
            (row.get("team") for row in markets.values() if row.get("team")), "—"
        )
        tags = []
        if is_starter:
            tags.append("STARTER")
        elif minute is not None and minute >= 24:
            tags.append("24+ min")
        if status in {"QUESTIONABLE", "DOUBTFUL", "DAY_TO_DAY"}:
            tags.append(status)
        if is_flip:
            tags.append("ROLE FLIP")
        flags = context.get(str(event_id), {})
        if team_key(team) in flags.get("b2b_teams", ()):
            tags.append("B2B")
        if flags.get("blowout"):
            tags.append("BLOWOUT")
        game = events.get(event_id, {})
        start = game.get("scheduled_start_utc") or game.get("event_start")
        if event_id in stale_events and any(v is not None for v in v4_values.values()):
            tags.append("v4 STALE")
        if not stale_events.get(event_id, (None, None, False))[2] and status not in {"OUT", "INACTIVE", "IR"}:
            values = {**v4_values, "PA": _sum_prop(v4_values, "PTS", "AST")}
            prop_players.append({
                "event_id": event_id, "player_id": player_id, "start_at": start,
                "name": name, "team": team, "values": values, "flags": tags,
                "star_out": (event_id, team_key(team)) in star_out_teams,
                "spread": _prop_game_spread(game, market_lines, "nba", generated_at),
            })
        if not is_starter and (minute is None or minute < 24):
            continue
        player_rows[event_id].append({
            "name": name, "team": team, "tags": ", ".join(tags) or "—", "minute": minute,
            "v2": v2_values, "v4": v4_values,
            "rank": v4_values.get("PRA") or v2_values.get("PRA") or v4_values.get("PTS") or v2_values.get("PTS") or 0,
        })

    displayed = {
        event_id: sorted(rows, key=lambda row: row["rank"], reverse=True)[:7]
        for event_id, rows in player_rows.items()
    }
    has_v4 = any(
        value is not None
        for rows in displayed.values() for row in rows for value in row["v4"].values()
    )
    v4_status = "v2 comparison; — means no matching v4 forecast" if has_v4 else (
        "v4 archive unavailable; v2 only" if v4_archive_error else
        "no matching v4 pregame snapshots yet; v2 only"
    )
    if stale_events:
        v4_status += "; retained older v4 shown as STALE"
    if v4_refresh_failed:
        v4_status += "; v4 refresh failed"
    lines = [
        f"# NBA cheat sheet — {day:%Y-%m-%d} ET",
        "",
        f"Generated: {generated_at.astimezone(EASTERN):%Y-%m-%d %I:%M %p ET}",
        f"Player projections: {MODEL_V4} ({v4_status})",
        f"OUT exclusions: {out_count} · Role Flips: {', '.join(sorted(flips)) if flips else 'None'}",
        "",
        "## Fair game lines",
        "",
    ]
    if lines_by_game:
        lines.extend([MARKET_LEGEND, ""])
        _table(lines, ["Game", "Fair spread", "Total", "Mkt", "Δ", "Forecast ET"], [
            (_nba_context_label(row, context.get(str(row.get("event_id")), {})), f"{row.get('home_team')} {_fmt_spread(row.get('fair_home_spread'))}",
             _fmt(row.get("projected_total")),
             *_market_cells(row, market_lines, "nba", generated_at),
             _fmt_timestamp(row.get("forecast_timestamp")))
            for row in sorted(lines_by_game, key=lambda row: row.get("scheduled_start_utc", ""))
        ])
    else:
        lines.append("No games scheduled.")
    _nba_game_line_edges(lines, lines_by_game, market_lines, context, generated_at)
    _top_prop_table(lines, root, "nba", prop_players, generated_at)
    if stale_events:
        lines.extend(["", "STALE edges use an older matched v4; withheld when roles or availability changed."])
    for event_id in sorted(displayed, key=lambda eid: _event_sort(events.get(eid, {}))):
        game = events.get(event_id, {})
        lines.extend(["", f"## {_game_label(game)}", ""])
        if event_id in stale_events:
            forecast_at, newer, changed = stale_events[event_id]
            lines.extend([
                f"⚠️ v4 STALE: retained pregame projection(s) from "
                f"{_fmt_timestamp(forecast_at)} ET or later; newer lineup "
                f"{_fmt_timestamp(newer)} ET. Latest OUT exclusions applied. "
                + ("Top Edges withheld (lineup changed)." if changed else "Latest roles/status unchanged."), "",
            ])
        table_rows = []
        for row in displayed[event_id]:
            vals = [f"{_fmt(row['v2'][market])}/{_fmt(row['v4'][market])}" for market in NBA_MARKETS]
            vals.append(f"{_nba_pa(row['v2'])}/{_nba_pa(row['v4'])}")
            table_rows.append([row["name"], row["team"], row["tags"], _fmt(row["minute"]), *vals])
        _table(lines, ["Player", "Team", "Tag", "Min", "PTS (v2/v4)", "REB (v2/v4)",
                       "AST (v2/v4)", "PRA (v2/v4)", "PA (v2/v4)"], table_rows)

    gaps = []
    for rows in player_rows.values():
        for row in rows:
            for market, limit in (("PTS", 2.0), ("REB", 1.5), ("AST", 1.5)):
                old, new = row["v2"].get(market), row["v4"].get(market)
                if old is not None and new is not None and abs(new - old) > limit:
                    gaps.append(f"{row['name']} {market}: v2 {_fmt(old)} vs v4 {_fmt(new)} (Δ {new-old:+.1f})")
    lines.extend(["", "## v2 vs v4 gaps", ""])
    lines.extend(gaps or ["No PTS, REB, or AST gaps above threshold."])
    return "\n".join(lines).rstrip() + "\n"


def _event_sort(row):
    return str(row.get("scheduled_start_utc") or row.get("event_start") or "")


def _fmt_timestamp(value):
    parsed = _parsed(value)
    return parsed.astimezone(EASTERN).strftime("%I:%M %p").lstrip("0") if parsed else "—"


NFL_DEPTH_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/teams"
NFL_UNAVAILABLE = {"o", "out", "i r", "inactive", "injured reserve", "ir", "suspended",
                   "physically unable to perform", "pup", "non football injury", "nfi"}


def _nfl_depth_chart(team):
    """Return ESPN offensive roles by athlete ID; an empty map means unverified."""
    if not team or not team.isascii() or not team.isalpha() or len(team) > 4:
        return {}
    request = Request(f"{NFL_DEPTH_URL}/{team.lower()}/depthcharts",
                      headers={"User-Agent": "the-edge daily report"})
    try:
        with urlopen(request, timeout=4) as response:
            payload = json.load(response)
    except (URLError, OSError, ValueError):
        return {}
    charts = payload.get("depthchart") if isinstance(payload, dict) else None
    if not isinstance(charts, list):
        return {}

    players = {}
    for chart in charts:
        positions = chart.get("positions") if isinstance(chart, dict) else None
        if not isinstance(positions, dict) or "qb" not in positions:
            continue
        for slot, group in positions.items():
            role = {"qb": "QB", "rb": "RB", "fb": "FB", "te": "TE"}.get(slot)
            if slot.startswith("wr") or slot in {"lwr", "rwr", "swr"}:
                role = "WR"
            if not role or not isinstance(group, dict):
                continue
            athletes = group.get("athletes")
            if not isinstance(athletes, list):
                continue
            for rank, athlete in enumerate(athletes):
                if not isinstance(athlete, dict) or not athlete.get("id"):
                    continue
                injuries = athlete.get("injuries")
                latest = max(
                    (i for i in injuries if isinstance(i, dict)),
                    key=lambda i: str(i.get("date") or ""), default={},
                ) if isinstance(injuries, list) else {}
                status = " ".join(str(latest.get("status") or "").lower().replace("-", " ").split())
                players.setdefault(str(athlete["id"]), (role, rank, status))
    return players


def _nfl_inactives(root, day):
    path = root / "forecasts" / "nfl_pregame_inactives.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}, False
    if not isinstance(payload, dict) or payload.get("slate_date_et") != day.isoformat():
        return {}, {}, False
    events, positions = payload.get("events"), payload.get("excluded_positions")
    exclusions = {
        (event, team): {str(player_id) for player_id in player_ids}
        for event, teams in events.items() if isinstance(teams, dict)
        for team, player_ids in teams.items() if isinstance(player_ids, list)
    } if isinstance(events, dict) else {}
    return exclusions, positions if isinstance(positions, dict) else {}, isinstance(events, dict)


def _nfl_players(rows):
    players = defaultdict(dict)
    for (player_id, market), row in rows.items():
        team = row.get("team")
        player = players[(team, player_id)]
        player["name"] = row.get("player_name") or player_id
        player["team"] = team
        player[market] = row.get("projected_value")
    return players


def _backup_qb(game, players, depth, exclusions, excluded_positions, *, same_day=False):
    """Compare with the leading archived QB before applying the game exclusion."""
    event = str(game.get("event_id"))
    event_positions = excluded_positions.get(event)
    for team in (game.get("home_team"), game.get("away_team")):
        chart = depth.get(team, {})
        ruled_out = exclusions.get((event, team), set())
        if same_day:
            # The game injury feed can omit season-long IR. A same-day
            # depth chart can still verify that a forecasted QB is unavailable.
            ruled_out = ruled_out | {
                pid for pid, (role, _, status) in chart.items()
                if role == "QB" and status in {"inactive", "out", "injured reserve", "ir"}
            }
        if not ruled_out:
            continue
        team_positions = event_positions.get(team) if isinstance(event_positions, dict) else {}
        candidates = []
        for (player_team, pid), player in players.items():
            if player_team != team or _number(player.get("PASS_YDS")) is None:
                continue
            role, rank, _ = chart.get(pid, (None, 999, ""))
            if role is None and isinstance(team_positions, dict):
                role = team_positions.get(pid)
            if role == "QB":
                candidates.append((pid, _number(player["PASS_YDS"]), rank))
        if candidates:
            primary = max(candidates, key=lambda row: (row[1], -row[2], row[0]))[0]
            if primary in ruled_out:
                return True
        elif not chart:
            # No verified roster for this team. A leading passing forecast can
            # warn about stale game lines, but cannot create a player role.
            passing = [
                (pid, _number(player.get("PASS_YDS")))
                for (player_team, pid), player in players.items()
                if player_team == team and _number(player.get("PASS_YDS")) is not None
            ]
            if passing and max(passing, key=lambda row: (row[1], row[0]))[0] in ruled_out:
                return True
    return False


def _nfl_script_team(game, market_lines, as_of):
    """Return the underdog team that crosses the report's script threshold."""
    market = matched_market_line(
        game, market_lines.get(("nfl", str(game.get("event_id")))), as_of=as_of,
    ) or {}
    spread = _number(market.get("market_home_spread"))
    if spread is None:
        spread = _number(game.get("fair_home_spread"))
    away_cutoff = 7.5 if game.get("neutral_site") else 6.5
    if spread is not None and spread <= -away_cutoff:
        return game.get("away_team")
    if spread is not None and spread >= 7.5:
        return game.get("home_team")
    return None


def _nfl_rb_tags(eligible):
    """Rank available backs by verified depth order, not projected yardage."""
    ranks = [(rank, pid) for pid, (role, rank, _) in eligible.items()
             if role == "RB" and isinstance(rank, int) and rank >= 0]
    return {pid: f"RB{number}" for number, (_, pid) in enumerate(sorted(ranks), 1)}


def _nfl_rb1_out(chart, ruled_out):
    """Check the unfiltered verified depth chart, before promoting active RB2."""
    first = [(pid, status) for pid, (role, rank, status) in chart.items()
             if role == "RB" and rank == 0]
    return len(first) == 1 and (first[0][0] in ruled_out or first[0][1] in NFL_UNAVAILABLE)


def _rush_plus_rec(player, tag):
    if tag == "QB":
        return "—"
    parts = [_number(player.get(market)) for market in ("RUSH_YDS", "REC_YDS")]
    values = [number for number in parts if number is not None]
    return f"{sum(values):.1f}" if values else "—"


def _nfl_report(root, day, generated_at, *, weather_clock=None):
    end_day = day + timedelta(days=7)
    games = _game_rows(root, "nfl", day, end_day, pregame_as_of=generated_at)
    for game in games:
        payload = _payload(game)
        if payload.get("neutral_site") is True:
            game["neutral_site"] = True
    forecasts = _forecast_rows(root, "forecast_archive.sqlite.gz", "nfl", {MODEL_V2}, day, end_day)
    by_event = defaultdict(dict)
    for row in forecasts:
        by_event[row.get("event_id")][(str(row.get("player_id")), row.get("market"))] = row
    exclusions, excluded_positions, has_inactives = _nfl_inactives(root, day)
    original_players = {event: _nfl_players(rows) for event, rows in by_event.items()}
    team_revisions = {}
    for row in forecasts:
        meta = _payload(row)
        revision = _parsed(meta.get("nfl_team_revision"))
        if revision is None or revision > generated_at:
            continue
        key = row.get("event_id"), row.get("team")
        if key not in team_revisions or revision > team_revisions[key][0]:
            team_revisions[key] = (revision, meta)
    # Do not mix stale individual snapshots into a newly reconciled team
    # forecast. Historical unmarked v2 remains readable for earlier slates.
    for event, rows in by_event.items():
        for key, row in list(rows.items()):
            team_revision = team_revisions.get((event, row.get("team")))
            if team_revision and _parsed(_payload(row).get("nfl_team_revision")) != team_revision[0]:
                del rows[key]
    players_by_event = {event: _nfl_players(rows) for event, rows in by_event.items()}
    # A historical date override cannot be verified with a current depth chart.
    team_codes = sorted({
        row["team"] for row in forecasts if row.get("team")
    }) if day == generated_at.astimezone(EASTERN).date() and games else []
    with ThreadPoolExecutor(max_workers=8) as pool:
        depth = dict(zip(team_codes, pool.map(_nfl_depth_chart, team_codes)))
    weather = load_weather(root)
    if weather_clock is not None and day == generated_at.astimezone(EASTERN).date():
        try:
            weather = capture_weather(root, games, observe=weather_observations_for_games, clock=weather_clock)
            generated_at = weather_clock()
        except OSError as exc:
            print(f"::warning::Could not archive NFL weather; using saved captures: {exc}")
    lines = [
        f"# NFL cheat sheet — {day:%Y-%m-%d} ET",
        "",
        f"Generated: {generated_at.astimezone(EASTERN):%Y-%m-%d %I:%M %p ET}",
        "Projection source: active opportunity-rate-v2 snapshots",
        f"OUT exclusions: {sum(map(len, exclusions.values()))} (game feed)",
        "Roles: ESPN depth charts, not confirmed starters. Weather: Open-Meteo pregame (game window); adjustments apply to Total only.",
        *([] if has_inactives else ["Same-day NFL exclusion snapshot not available."]),
        "",
        "## Fair game lines (today + next 6 days)",
        "",
    ]
    prop_players = []
    receiver_holds = set()
    if games:
        market_lines = load_market_lines(root)
        lines.extend([MARKET_LEGEND, ""])
        fair_rows = []
        for game in sorted(games, key=_event_sort):
            event = game.get("event_id")
            label = _game_label(game)
            backup_qb = _backup_qb(
                game, original_players.get(event, {}), depth, exclusions, excluded_positions,
                same_day=_event_day(game) == day,
            )
            if backup_qb:
                label += " ⚠️ BACKUP QB"
            if _event_day(game) == day:
                spread = _prop_game_spread(game, market_lines, "nfl", generated_at)
                for (team, player_id), player in players_by_event.get(event, {}).items():
                    chart = depth.get(team, {})
                    role, _, status = chart.get(player_id, ("", 0, ""))
                    ruled_out = exclusions.get((str(event), team), set())
                    if (status in NFL_UNAVAILABLE or player_id in ruled_out
                            or role not in {"QB", "WR", "TE", "RB", "FB"}):
                        continue
                    qbs = sorted((rank, pid) for pid, (r, rank, st) in chart.items()
                                 if r == "QB" and isinstance(rank, int) and rank >= 0
                                 and st not in NFL_UNAVAILABLE and pid not in ruled_out)
                    current_qb = qbs[0][1] if qbs else None
                    values = {**player, "RUSH+REC": _sum_prop(player, "RUSH_YDS", "REC_YDS")}
                    if role != "QB" or player_id != current_qb:
                        values.pop("PASS_YDS", None)
                    revision = team_revisions.get((event, team))
                    # If the verified QB changed since the last batch, don't
                    # expose receiver edges calculated for the former QB.
                    if revision:
                        metadata = revision[1]
                        if (current_qb is None or current_qb != metadata.get("nfl_active_qb_id")
                                or metadata.get("nfl_qb_projection_available") is not True):
                            values.pop("REC_YDS", None)
                            values.pop("RUSH+REC", None)
                            receiver_holds.add(team)
                    prop_players.append({
                        "name": player["name"], "team": team, "event_id": event,
                        "player_id": player_id, "start_at": game.get("scheduled_start_utc"),
                        "values": values,
                        "role": role, "rb1_out": _nfl_rb1_out(chart, ruled_out),
                        "flags": [status.upper().replace(" ", "_")] + (["⚠️ BACKUP QB"] if backup_qb else []),
                        "spread": spread,
                    })
            adjusted, weather_tag = weather_adjusted_game(game, weather, generated_at)
            fair_rows.append((
                label, f"{game.get('home_team')} {_fmt_spread(game.get('fair_home_spread'))}",
                _fmt(adjusted.get("projected_total")), *_market_cells(adjusted, market_lines, "nfl", generated_at),
                _fmt_timestamp(game.get("forecast_timestamp")), weather_tag,
            ))
        _table(lines, ["Game", "Fair spread", "Total", "Mkt", "Δ", "Forecast ET", "Weather"], fair_rows)
    else:
        lines.append("No games scheduled.")
    _top_prop_table(lines, root, "nfl", prop_players, generated_at)
    if receiver_holds:
        lines.extend(["", "Receiving/combined Top Edges withheld pending verified QB refresh: "
                      + ", ".join(sorted(receiver_holds)) + "."])
    if not games:
        return "\n".join(lines).rstrip() + "\n"

    for game in sorted(games, key=_event_sort):
        event = game.get("event_id")
        players = players_by_event.get(event, {})
        if not players and _event_day(game) != day:
            continue
        teams = sorted({team for team in (game.get("home_team"), game.get("away_team")) if team})
        chosen = []
        script_team = _nfl_script_team(game, market_lines, generated_at)
        for team in teams:
            chart = depth.get(team, {})
            ruled_out = exclusions.get((str(event), team), set())
            eligible = {
                player_id: (role, rank, status)
                for player_id, (role, rank, status) in chart.items()
                if status not in NFL_UNAVAILABLE and player_id not in ruled_out
            }
            qb_id = min(
                (pid for pid in eligible if eligible[pid][0] == "QB"),
                key=lambda pid: eligible[pid][1], default=None,
            )
            qb = players.get((team, qb_id))
            if qb and qb.get("PASS_YDS") is not None:
                chosen.append(("QB", qb, eligible[qb_id][2], False))
            rbs, catchers, depth_receivers = [], [], []
            rb_tags = _nfl_rb_tags(eligible)
            # ESPN may split WRs across LWR/RWR/SWR groups. Cover the
            # highest active depth slots rather than ranking away a slot
            # receiver simply because his projected volume is smaller.
            required_receivers = set()
            for role, limit in (("WR", 4), ("TE", 2)):
                ranked = sorted(
                    (pid for pid in eligible if eligible[pid][0] == role),
                    key=lambda pid: eligible[pid][1] if isinstance(eligible[pid][1], int) and eligible[pid][1] >= 0 else 999,
                )
                required_receivers.update(ranked[:limit])
            for player_id, (role, _, status) in eligible.items():
                player = players.get((team, player_id))
                if not player:
                    continue
                if role == "RB" and player.get("RUSH_YDS") is not None:
                    tag = rb_tags.get(player_id, "RB")
                    if tag in {"RB1", "RB2", "RB"}:
                        rbs.append((tag, player, status, script_team == team))
                if role in {"WR", "TE", "RB", "FB"} and any(
                    player.get(market) is not None for market in ("REC_YDS", "REC")
                ):
                    candidate = ("REC", player, status, role == "RB" and script_team == team)
                    if player_id in required_receivers:
                        depth_receivers.append(candidate)
                    # Preserve the existing receiving leaders, including RBs.
                    catchers.append(candidate)
            chosen.extend(sorted(rbs, key=lambda row: (row[0] == "RB", row[0], -row[1]["RUSH_YDS"]))[:2])
            receiving_leaders = sorted(
                catchers, key=lambda row: (row[1].get("REC") or 0, row[1].get("REC_YDS") or 0),
                reverse=True,
            )[:3]
            chosen.extend(receiving_leaders)
            chosen.extend(row for row in depth_receivers if row not in receiving_leaders)
        lines.extend(["", f"## {_game_label(game)}", ""])
        missing = [team for team in teams if not depth.get(team)] if players else []
        if missing:
            lines.extend(["No verified depth chart for " + ", ".join(missing) + ".", ""])
        if chosen:
            _table(lines, ["Player", "Team", "Tag", "PASS_YDS", "RUSH_YDS", "REC", "REC_YDS", "RUSH+REC"], [
                (p["name"], p["team"], (f"{tag} ({status})" if status else tag) + (" ⚠️ SCRIPT" if script else ""),
                 _fmt(p.get("PASS_YDS")), _fmt(p.get("RUSH_YDS")), _fmt(p.get("REC")),
                 _fmt(p.get("REC_YDS")), _rush_plus_rec(p, tag))
                for tag, p, status, script in chosen
            ])
        elif players:
            lines.append("No eligible v2 player projections with verified positions.")
        else:
            lines.append("No v2 player projections available.")
    return "\n".join(lines).rstrip() + "\n"


def export_reports(root: Path, *, now=None, report_day=None, league=None, v4_refresh_failed=False,
                   archive_nfl_weather=False):
    root = Path(root)
    weather_clock = (lambda: now) if now is not None else (lambda: datetime.now(timezone.utc))
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    day = report_day or now.astimezone(EASTERN).date()
    reports = root / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    paths = {"date_et": day.isoformat()}
    for name, render in (("nba", _nba_report), ("nfl", _nfl_report)):
        if league is None or league == name:
            path = reports / f"today_{name}.md"
            options = {"v4_refresh_failed": True} if name == "nba" and v4_refresh_failed else {}
            if name == "nfl" and archive_nfl_weather:
                options["weather_clock"] = weather_clock
            path.write_text(render(root, day, now, **options), encoding="utf-8")
            paths[name] = path
    return paths


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."),
                        help="historical-data checkout root (default: current directory)")
    parser.add_argument("--date", type=date.fromisoformat,
                        help="Eastern slate date override (defaults to today ET)")
    parser.add_argument("--league", choices=("nba", "nfl"),
                        help="Only write this league's report (default: both)")
    parser.add_argument("--v4-refresh-failed", action="store_true",
                        help="Label saved v4 comparisons after a failed NBA shadow refresh")
    parser.add_argument("--archive-nfl-weather", action="store_true",
                        help="Capture pre-kickoff NFL weather for publication with the report")
    args = parser.parse_args(argv)
    result = export_reports(args.root, report_day=args.date, league=args.league,
                            v4_refresh_failed=args.v4_refresh_failed, archive_nfl_weather=args.archive_nfl_weather)
    paths = " and ".join(str(path) for key, path in result.items() if key != "date_et")
    print(f"Wrote {paths} for {result['date_et']} ET")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
