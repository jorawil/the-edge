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
from pathlib import Path
from statistics import mean
from urllib.error import URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

if __package__:
    from .collect_espn_game_lines import load_market_lines
    from .game_line_grading import game_line_deltas, matched_market_line
    from .nfl_stadium_weather import weather_for_games
else:
    from collect_espn_game_lines import load_market_lines
    from game_line_grading import game_line_deltas, matched_market_line
    from nfl_stadium_weather import weather_for_games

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


def _forecast_rows(root, archive_name, sport, versions, start_day, end_day):
    rows = _rows(root / "forecasts" / archive_name, "forecast_snapshots")
    selected = [
        row for row in rows
        if str(row.get("sport", "")).lower() == sport
        and any(row.get("model_version") == version or str(row.get("model_version", "")).startswith(version + ":")
                for version in versions)
        and (day := _event_day(row)) is not None
        and start_day <= day < end_day
    ]
    return _latest(selected, ("event_id", "player_id", "market", "model_version"),
                   ("projection_at", "archived_at"))


def _game_rows(root, sport, start_day, end_day):
    rows = _rows(root / "forecasts" / "game_outcomes.sqlite.gz", "game_forecasts")
    selected = [
        row for row in rows
        if row.get("sport") == sport and row.get("model_version") == GAME_MODEL
        and (day := _event_day(row)) is not None and start_day <= day < end_day
    ]
    return _latest(selected, ("sport", "event_id"), ("forecast_timestamp",))


def _lineup_rows(root, day):
    rows = _rows(root / "forecasts" / "nba_pregame_lineups.sqlite.gz", "snapshots")
    eligible = [
        row for row in rows if row.get("slate_date_et") == day.isoformat()
        and row.get("is_pregame") == 1 and row.get("source") in {"ESPN", "ESPN+NBA CDN"}
        and (_parsed(row.get("captured_at_utc")) is not None)
        and (_parsed(row.get("tipoff_utc")) is not None)
        and _parsed(row["captured_at_utc"]) < _parsed(row["tipoff_utc"])
    ]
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


def _game_label(row):
    away = row.get("away_team") or row.get("away") or "Away"
    home = row.get("home_team") or row.get("home") or "Home"
    return f"{away} @ {home}"


def _read_nba_minutes(root, day):
    path = root / "data" / "nba" / "games.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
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
            if minutes is not None and minutes > 0 and player.get("athlete_id") is not None:
                per_player[str(player["athlete_id"])].append((when, minutes))
    return {
        player_id: mean(value for _, value in sorted(values)[-5:])
        for player_id, values in per_player.items()
    }


def _nba_v4_gaps(root, day, player_rows, pregame_map, lineups):
    try:
        rows = _forecast_rows(
            root, "opportunity_rate_v4_shadow.sqlite.gz", "nba", {MODEL_V4}, day,
            day + timedelta(days=1),
        )
    except (OSError, EOFError, sqlite3.Error):
        return ["v4 shadow archive unavailable."]
    v4 = {(row.get("event_id"), str(row.get("player_id")), row.get("market")): row
          for row in rows}
    matches, gaps = 0, []
    for event_id, starters in sorted(player_rows.items(), key=lambda entry: str(entry[0])):
        for player in sorted(starters, key=lambda row: (-row["rank"], row["name"])):
            if not player["is_starter"]:
                continue
            player_id = player["player_id"]
            lineup = lineups.get((event_id, player_id), {})
            changes = []
            for market, limit in (("REB", 1.5), ("AST", 1.5), ("PRA", 2.5)):
                key = event_id, player_id, market
                source, shadow = pregame_map.get(key), v4.get(key)
                if not source or not shadow:
                    continue
                parent_time = _parsed(source.get("projection_at"))
                meta = _payload(shadow)
                if parent_time is None or _parsed(meta.get("v3_projection_at")) != parent_time:
                    continue
                if source.get("snapshot_id") and meta.get("v3_snapshot_id") != source["snapshot_id"]:
                    continue
                current_capture = _parsed(lineup.get("captured_at_utc"))
                if current_capture is not None and current_capture != _parsed(meta.get("lineup_captured_at")):
                    continue
                old, new = _number(source.get("projected_value")), _number(shadow.get("projected_value"))
                if old is None or new is None:
                    continue
                matches += 1
                if abs(new - old) + 1e-9 >= limit:
                    changes.append(f"{market} {_fmt(old)}→{_fmt(new)} ({new-old:+.1f})")
            if changes:
                gaps.append(f"- {player['name']} ({player['team']}): " + " · ".join(changes))
    if gaps:
        return gaps
    return ["No REB, AST, or PRA gaps at threshold."] if matches else ["No matching v4 pregame snapshots yet."]


def _nba_report(root, day, generated_at, *, v4_refresh_failed=False):
    today_end = day + timedelta(days=1)
    v2 = _forecast_rows(root, "forecast_archive.sqlite.gz", "nba", {MODEL_V2}, day, today_end)
    v3_rows = _forecast_rows(
        root, "opportunity_rate_v3_shadow.sqlite.gz", "nba",
        {MODEL_V3, MODEL_V3_PREGAME}, day, today_end,
    )
    lines_by_game = _game_rows(root, "nba", day, today_end)
    lineups = _lineup_rows(root, day)
    minutes_by_player = _read_nba_minutes(root, day)

    v2_map, morning_map, pregame_map = {}, {}, {}
    for row in v2:
        v2_map[(row.get("event_id"), str(row.get("player_id")), row.get("market"))] = row
    for row in v3_rows:
        key = (row.get("event_id"), str(row.get("player_id")), row.get("market"))
        target = pregame_map if row.get("model_version") == MODEL_V3_PREGAME else morning_map
        target[key] = row

    events = {}
    for row in [*lines_by_game, *v2, *v3_rows]:
        events.setdefault(row.get("event_id"), row)
    by_player = defaultdict(dict)
    for row in [*v2, *v3_rows]:
        key = (row.get("event_id"), str(row.get("player_id")))
        by_player[key][row.get("market")] = row

    out_count = sum(1 for row in lineups.values() if row.get("injury_status") == "OUT")
    flips = set()
    player_rows = defaultdict(list)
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
        v2_values, v3_values, v3_sources = {}, {}, set()
        for market in NBA_MARKETS:
            key = (event_id, player_id, market)
            old = v2_map.get(key)
            v2_values[market] = _number(old.get("projected_value")) if old else None
            v3_values[market] = None
            for candidate, source in ((pregame_map.get(key), MODEL_V3_PREGAME),
                                      (morning_map.get(key), MODEL_V3)):
                value = _number(candidate.get("projected_value")) if candidate else None
                if value is not None:
                    v3_values[market] = value
                    v3_sources.add(source)
                    # Only a displayed pregame forecast can supply a flip.
                    # Morning fallbacks and 3PM cannot overwrite that metadata.
                    if flip_meta is None and source == MODEL_V3_PREGAME:
                        meta = _payload(candidate).get("role_metadata") or {}
                        if meta.get("is_role_flip"):
                            flip_meta = meta
                    break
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
        if not is_starter and (minute is None or minute < 24):
            continue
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
        player_rows[event_id].append({
            "name": name, "team": team, "tags": ", ".join(tags) or "—", "minute": minute,
            "v2": v2_values, "v3": v3_values, "v3_sources": v3_sources,
            "is_starter": is_starter, "player_id": player_id,
            "rank": v3_values.get("PRA") or v2_values.get("PRA") or v3_values.get("PTS") or v2_values.get("PTS") or 0,
        })

    displayed = {
        event_id: sorted(rows, key=lambda row: row["rank"], reverse=True)[:7]
        for event_id, rows in player_rows.items()
    }
    sources = {source for rows in displayed.values() for row in rows for source in row["v3_sources"]}
    if MODEL_V3_PREGAME in sources:
        v3_mode = MODEL_V3_PREGAME
        if MODEL_V3 in sources:
            v3_mode += " (some values use morning v3)"
    elif MODEL_V3 in sources:
        v3_mode = "morning opportunity-rate-v3"
    else:
        v3_mode = "v3 unavailable"
    lines = [
        f"# NBA cheat sheet — {day:%Y-%m-%d} ET",
        "",
        f"Generated: {generated_at.astimezone(EASTERN):%Y-%m-%d %I:%M %p ET}",
        f"Player projections: {v3_mode} (v2 shown alongside)",
        f"OUT exclusions: {out_count} · Role Flips: {', '.join(sorted(flips)) if flips else 'None'}",
        "",
        "## Fair game lines",
        "",
    ]
    if lines_by_game:
        market_lines = load_market_lines(root)
        lines.extend([MARKET_LEGEND, ""])
        _table(lines, ["Game", "Fair spread", "Total", "Mkt", "Δ", "Forecast ET"], [
            (_game_label(row), f"{row.get('home_team')} {_fmt_spread(row.get('fair_home_spread'))}",
             _fmt(row.get("projected_total")),
             *_market_cells(row, market_lines, "nba", generated_at),
             _fmt_timestamp(row.get("forecast_timestamp")))
            for row in sorted(lines_by_game, key=lambda row: row.get("scheduled_start_utc", ""))
        ])
    else:
        lines.append("No games scheduled.")
    for event_id in sorted(displayed, key=lambda eid: _event_sort(events.get(eid, {}))):
        game = events.get(event_id, {})
        lines.extend(["", f"## {_game_label(game)}", ""])
        table_rows = []
        for row in displayed[event_id]:
            vals = [f"{_fmt(row['v2'][market])}/{_fmt(row['v3'][market])}" for market in NBA_MARKETS]
            vals.append(f"{_nba_pa(row['v2'])}/{_nba_pa(row['v3'])}")
            table_rows.append([row["name"], row["team"], row["tags"], _fmt(row["minute"]), *vals])
        _table(lines, ["Player", "Team", "Tag", "Min", "PTS (v2/v3)", "REB (v2/v3)",
                       "AST (v2/v3)", "PRA (v2/v3)", "PA (v2/v3)"], table_rows)

    gaps = []
    for rows in player_rows.values():
        for row in rows:
            for market, limit in (("PTS", 2.0), ("REB", 1.5), ("AST", 1.5)):
                old, new = row["v2"].get(market), row["v3"].get(market)
                if old is not None and new is not None and abs(new - old) > limit:
                    gaps.append(f"{row['name']} {market}: v2 {_fmt(old)} vs v3 {_fmt(new)} (Δ {new-old:+.1f})")
    lines.extend(["", "## v2 vs v3 gaps", ""])
    lines.extend(gaps or ["No PTS, REB, or AST gaps above threshold."])
    lines.extend(["", "## v3 vs v4 gaps", ""])
    if v4_refresh_failed:
        lines.extend(["v4 refresh failed; showing saved matches only.", ""])
    lines.extend(_nba_v4_gaps(root, day, player_rows, pregame_map, lineups))
    return "\n".join(lines).rstrip() + "\n"


def _event_sort(row):
    return str(row.get("scheduled_start_utc") or row.get("event_start") or "")


def _fmt_timestamp(value):
    parsed = _parsed(value)
    return parsed.astimezone(EASTERN).strftime("%I:%M %p").lstrip("0") if parsed else "—"


NFL_DEPTH_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/teams"
NFL_UNAVAILABLE = {"out", "inactive", "injured reserve", "ir", "suspended",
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


def _rush_plus_rec(player, tag):
    if tag == "QB":
        return "—"
    parts = [_number(player.get(market)) for market in ("RUSH_YDS", "REC_YDS")]
    values = [number for number in parts if number is not None]
    return f"{sum(values):.1f}" if values else "—"


def _nfl_report(root, day, generated_at):
    end_day = day + timedelta(days=7)
    games = _game_rows(root, "nfl", day, end_day)
    forecasts = _forecast_rows(root, "forecast_archive.sqlite.gz", "nfl", {MODEL_V2}, day, end_day)
    by_event = defaultdict(dict)
    for row in forecasts:
        by_event[row.get("event_id")][(str(row.get("player_id")), row.get("market"))] = row
    exclusions, excluded_positions, has_inactives = _nfl_inactives(root, day)
    players_by_event = {event: _nfl_players(rows) for event, rows in by_event.items()}
    # A historical date override cannot be verified with a current depth chart.
    team_codes = sorted({
        row["team"] for row in forecasts if row.get("team")
    }) if day == generated_at.astimezone(EASTERN).date() and games else []
    with ThreadPoolExecutor(max_workers=8) as pool:
        depth = dict(zip(team_codes, pool.map(_nfl_depth_chart, team_codes)))
    weather = weather_for_games(games) if games else {}
    lines = [
        f"# NFL cheat sheet — {day:%Y-%m-%d} ET",
        "",
        f"Generated: {generated_at.astimezone(EASTERN):%Y-%m-%d %I:%M %p ET}",
        "Projection source: active opportunity-rate-v2 snapshots",
        f"OUT exclusions: {sum(map(len, exclusions.values()))} (game feed)",
        "Roles: ESPN depth charts, not confirmed starters. Weather: Open-Meteo (game window).",
        *([] if has_inactives else ["Same-day NFL exclusion snapshot not available."]),
        "",
        "## Fair game lines (today + next 6 days)",
        "",
    ]
    if games:
        market_lines = load_market_lines(root)
        lines.extend([MARKET_LEGEND, ""])
        fair_rows = []
        for game in sorted(games, key=_event_sort):
            event = game.get("event_id")
            label = _game_label(game)
            if _backup_qb(
                game, players_by_event.get(event, {}), depth, exclusions, excluded_positions,
                same_day=_event_day(game) == day,
            ):
                label += " ⚠️ BACKUP QB"
            fair_rows.append((
                label, f"{game.get('home_team')} {_fmt_spread(game.get('fair_home_spread'))}",
                _fmt(game.get("projected_total")), *_market_cells(game, market_lines, "nfl", generated_at),
                _fmt_timestamp(game.get("forecast_timestamp")), weather.get(event, "N/A"),
            ))
        _table(lines, ["Game", "Fair spread", "Total", "Mkt", "Δ", "Forecast ET", "Weather"], fair_rows)
    else:
        lines.append("No games scheduled.")
    if not games:
        return "\n".join(lines).rstrip() + "\n"

    for game in sorted(games, key=_event_sort):
        event = game.get("event_id")
        players = players_by_event.get(event, {})
        if not players and _event_day(game) != day:
            continue
        teams = sorted({team for team in (game.get("home_team"), game.get("away_team")) if team})
        chosen = []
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
                chosen.append(("QB", qb, eligible[qb_id][2]))
            rbs, catchers = [], []
            for player_id, (role, _, status) in eligible.items():
                player = players.get((team, player_id))
                if not player:
                    continue
                if role == "RB" and player.get("RUSH_YDS") is not None:
                    rbs.append(("RB", player, status))
                if role in {"WR", "TE", "RB", "FB"} and any(
                    player.get(market) is not None for market in ("REC_YDS", "REC")
                ):
                    catchers.append(("REC", player, status))
            chosen.extend(sorted(rbs, key=lambda row: row[1]["RUSH_YDS"], reverse=True)[:2])
            chosen.extend(sorted(
                catchers, key=lambda row: (row[1].get("REC") or 0, row[1].get("REC_YDS") or 0),
                reverse=True,
            )[:3])
        lines.extend(["", f"## {_game_label(game)}", ""])
        missing = [team for team in teams if not depth.get(team)] if players else []
        if missing:
            lines.extend(["No verified depth chart for " + ", ".join(missing) + ".", ""])
        if chosen:
            _table(lines, ["Player", "Team", "Tag", "PASS_YDS", "RUSH_YDS", "REC", "REC_YDS", "RUSH+REC"], [
                (p["name"], p["team"], f"{tag} ({status})" if status else tag,
                 _fmt(p.get("PASS_YDS")), _fmt(p.get("RUSH_YDS")), _fmt(p.get("REC")),
                 _fmt(p.get("REC_YDS")), _rush_plus_rec(p, tag))
                for tag, p, status in chosen
            ])
        elif players:
            lines.append("No eligible v2 player projections with verified positions.")
        else:
            lines.append("No v2 player projections available.")
    return "\n".join(lines).rstrip() + "\n"


def export_reports(root: Path, *, now=None, report_day=None, league=None, v4_refresh_failed=False):
    root = Path(root)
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
    args = parser.parse_args(argv)
    result = export_reports(args.root, report_day=args.date, league=args.league,
                            v4_refresh_failed=args.v4_refresh_failed)
    paths = " and ".join(str(path) for key, path in result.items() if key != "date_et")
    print(f"Wrote {paths} for {result['date_et']} ET")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
