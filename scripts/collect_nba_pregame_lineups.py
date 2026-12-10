"""Collect timestamped ESPN NBA availability and lineup snapshots."""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import unicodedata
from contextlib import closing
from dataclasses import astuple, dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
NBA_CDN = "https://cdn.nba.com/static/json/liveData"
EASTERN = ZoneInfo("America/New_York")
FETCH_ERRORS = (OSError, ValueError)
STATUS_MAP = {
    "OUT": "OUT", "O": "OUT", "SUSPENSION": "OUT", "SUSPENDED": "OUT",
    "DOUBTFUL": "DOUBTFUL", "D": "DOUBTFUL",
    "QUESTIONABLE": "QUESTIONABLE", "Q": "QUESTIONABLE",
    "DAY_TO_DAY": "DAY_TO_DAY", "DAYTODAY": "DAY_TO_DAY", "DTD": "DAY_TO_DAY", "GTD": "DAY_TO_DAY",
    "PROBABLE": "PROBABLE", "P": "PROBABLE",
    "ACTIVE": "ACTIVE", "AVAILABLE": "ACTIVE",
}
PREGAME_STATUSES = {"STATUS_SCHEDULED", "STATUS_PRE_GAME", "STATUS_DELAYED"}


@dataclass(frozen=True)
class SnapshotRow:
    captured_at_utc: str
    slate_date_et: str
    espn_event_id: str
    tipoff_utc: str
    team_abbr: str
    espn_athlete_id: str
    player_name: str
    injury_status: str
    injury_detail: str
    expected_role: str
    role_confidence: str
    source: str
    is_pregame: bool
    captured_at_bucket: str


def utc_now():
    return datetime.now(timezone.utc)


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("expected a timestamp with a UTC offset")
    return parsed.astimezone(timezone.utc)


def slate_date(now, override=None):
    if override is not None:
        parsed = date.fromisoformat(override)
        if parsed.isoformat() != override:
            raise ValueError("use YYYY-MM-DD")
        return parsed
    return now.astimezone(EASTERN).date()


def fetch_json(url, *, timeout=8):
    request = Request(url, headers={"User-Agent": "the-edge NBA pregame collector"})
    with urlopen(request, timeout=timeout) as response:
        payload = json.load(response)
    if not isinstance(payload, dict):
        raise ValueError("expected a JSON object")
    return payload


def optional_espn(path, warnings):
    try:
        return fetch_json(f"{ESPN}/{path}")
    except FETCH_ERRORS as error:
        warnings.append(f"{path} ({error})")
        return {}


def is_pregame(status, tipoff, now):
    return (
        status.get("state") == "pre"
        and status.get("name", "STATUS_SCHEDULED") in PREGAME_STATUSES
        and not status.get("completed")
        and now < tipoff
    )


def athlete_id(athlete):
    if athlete.get("id"):
        return str(athlete["id"])
    # ESPN's league injury feed can omit athlete.id. Its player-card link
    # carries the same native ID. The enclosing injury record has its own ID.
    for link in athlete.get("links", []):
        match = re.search(r"/nba/player/_/id/(\d+)(?:/|$)", link.get("href", ""))
        if match:
            return match[1]
    return None


def injury_rows(payload, team_id):
    if isinstance(payload, dict) and str(payload.get("team", {}).get("id", "")) == team_id:
        return payload.get("injuries", [])
    groups = payload.get("injuries", []) if isinstance(payload, dict) else payload
    matched = [
        group for group in groups
        if str(group.get("team", group).get("id", "")) == team_id
    ]
    return [injury for group in matched for injury in group.get("injuries", [])]


def injury_status(record):
    kind = record.get("type") or {}
    fantasy = (record.get("details") or {}).get("fantasyStatus") or {}
    for value in (record.get("status"), kind.get("name"), fantasy.get("description")):
        if isinstance(value, str):
            key = re.sub(r"[^A-Z]+", "_", value.upper().strip()).removeprefix("INJURY_STATUS_")
            if key in STATUS_MAP:
                return STATUS_MAP[key]
    return None


def injury_detail(record):
    details = record.get("details") or {}
    return (
        record.get("shortComment") or record.get("longComment")
        or ", ".join(dict.fromkeys(details[k] for k in ("side", "location", "type", "detail")
                                  if details.get(k)))
        or record.get("description") or ""
    )


def depth_positions(payload):
    for chart in payload.get("depthchart", []):
        positions = chart.get("positions", {})
        if positions:
            return [position.get("athletes", []) for position in positions.values()]
    return []


def lineup_entries(summary, team_id):
    for groups in (summary.get("boxscore", {}).get("players", []), summary.get("rosters", [])):
        for group in groups:
            if str(group.get("team", {}).get("id", "")) != team_id:
                continue
            yield from group.get("athletes", [])
            yield from group.get("roster", [])
            for stats in group.get("statistics", []):
                yield from stats.get("athletes", [])


def project_starters(positions, confirmed, out):
    """Keep available first choices ahead of promotions from other positions."""
    positions = [position for position in positions if position]
    starters = set(confirmed)
    filled_slots = set()
    for pid in sorted(confirmed):
        slots = [index for index, position in enumerate(positions)
                 if pid in position and index not in filled_slots]
        if slots:
            best = min(slots, key=lambda index: (
                positions[index][0] != pid,
                positions[index][0] not in out,
                positions[index].index(pid),
            ))
            filled_slots.add(best)
    vacancies = []
    for index, position in enumerate(positions):
        if index in filled_slots:
            continue
        first = position[0]
        if first in out or first in starters:
            vacancies.append(position[1:])
        elif len(starters) < 5:
            starters.add(first)
    for backups in vacancies:
        replacement = next((pid for pid in backups if pid not in out and pid not in starters), None)
        if replacement and len(starters) < 5:
            starters.add(replacement)
    return starters


def team_players(team_id, summary, depth, team_injuries, league_injuries, pregame,
                 *, roster=(), nba_starters=()):
    names = {}
    injuries = {}
    confirmed = set()

    def add_athlete(athlete):
        pid = athlete_id(athlete)
        if pid:
            name = athlete.get("displayName") or athlete.get("fullName") or athlete.get("shortName")
            if name or pid not in names:
                names[pid] = name or pid
        return pid

    def add_injury(record, athlete):
        status = injury_status(record)
        if not status:
            return
        pid = add_athlete(athlete)
        if not pid:
            return
        detail = injury_detail(record)
        updated = record.get("date") or ""
        old_status, old_detail, old_updated = injuries.get(pid, (None, "", ""))
        if updated and old_updated and updated < old_updated:
            return
        injuries[pid] = (status, detail or (old_detail if status == old_status else ""), updated)

    for record in injury_rows(league_injuries, team_id):
        add_injury(record, record.get("athlete", {}))

    positions = []
    for entries in depth_positions(depth):
        position = []
        for athlete in entries:
            pid = add_athlete(athlete)
            if pid:
                position.append(pid)
                for record in athlete.get("injuries", []):
                    add_injury(record, athlete)
        positions.append(position)

    # ESPN team endpoints may return a flat injury list. Game and league
    # endpoints group injury entries by team.
    team_records = team_injuries.get("injuries", [])
    for record in [*injury_rows(team_injuries, team_id),
                   *(record for record in team_records if "athlete" in record)]:
        add_injury(record, record.get("athlete", {}))
    for record in injury_rows(summary, team_id):
        add_injury(record, record.get("athlete", {}))

    for entry in lineup_entries(summary, team_id):
        pid = add_athlete(entry.get("athlete", {}))
        if pid and pregame and entry.get("starter") is True:
            confirmed.add(pid)

    for athlete in roster:
        add_athlete(athlete)
    cdn_confirmed = set()
    if pregame and not confirmed and nba_starters:
        name_ids = {}
        for pid, name in names.items():
            name_ids.setdefault(_name_key(name), []).append(pid)
        cdn_confirmed = {
            name_ids[name][0] for name in nba_starters if name and len(name_ids.get(name, ())) == 1
        }
        confirmed.update(cdn_confirmed)

    out = {pid for pid, (status, _, _) in injuries.items() if status == "OUT"}
    confirmed -= out
    projected = project_starters(positions, confirmed, out)
    for pid, name in names.items():
        known_role = pid in confirmed or pid in projected or any(positions) or len(confirmed) == 5
        status, detail, _ = injuries.get(pid, ("ACTIVE" if known_role else "UNKNOWN", "", ""))
        if pid in confirmed:
            role, confidence = "starter", "confirmed_nba_cdn" if pid in cdn_confirmed else "confirmed_pregame"
        elif pid in projected:
            role, confidence = "starter", "projected_depth_chart"
        elif pid in out:
            role, confidence = "out", "projected_depth_chart" if any(positions) else "injury_only"
        elif known_role:
            role, confidence = "bench", "projected_depth_chart"
        else:
            role, confidence = "unknown", "injury_only"
        yield pid, name, status, detail, role, confidence


def _name_key(name):
    normalized = unicodedata.normalize("NFKD", name).casefold()
    return "".join(char for char in normalized if char.isalnum())


# ESPN and NBA.com use different abbreviations for these teams.
_NBA_TEAM_NAMES = {"GS": "GSW", "NO": "NOP", "NY": "NYK", "SA": "SAS", "UTAH": "UTA",
                   "WSH": "WAS", "BKN": "BKN", "BRK": "BKN", "PHO": "PHX"}


def _nba_team(abbr):
    return _NBA_TEAM_NAMES.get(abbr, abbr)


def _cdn_pregame_games(day):
    scoreboard = fetch_json(f"{NBA_CDN}/scoreboard/todaysScoreboard_00.json", timeout=3)["scoreboard"]
    if scoreboard.get("gameDate") != day.isoformat():
        return []
    return [game for game in scoreboard["games"]
            if game.get("gameStatus") == 1 and game.get("gameTimeUTC")
            and timestamp(game["gameTimeUTC"]) > utc_now()]


def _cdn_starters(game):
    box = fetch_json(f"{NBA_CDN}/boxscore/boxscore_{game['gameId']}.json", timeout=3)["game"]
    if box.get("gameStatus") != 1 or utc_now() >= timestamp(game["gameTimeUTC"]):
        return {}
    return {
        side: {_name_key(player.get("name") or " ".join((player.get("firstName", ""),
                                                         player.get("familyName", ""))))
               for player in box[side].get("players", [])
               if player.get("starter") in ("1", 1, True)}
        for side in ("awayTeam", "homeTeam")
    }


def probe_nba_cdn(day):
    try:
        scoreboard = fetch_json(f"{NBA_CDN}/scoreboard/todaysScoreboard_00.json", timeout=3)["scoreboard"]
        if scoreboard.get("gameDate") != day.isoformat():
            return "reachable (scoreboard is for a different date)"
        game = next((game for game in scoreboard["games"]
                     if game.get("gameStatus") == 1
                     and game.get("gameTimeUTC")
                     and timestamp(game["gameTimeUTC"]) > utc_now()), None)
        if game is None:
            return "reachable (no pre-tip game to probe)"
        box = fetch_json(f"{NBA_CDN}/boxscore/boxscore_{game['gameId']}.json", timeout=3)["game"]
        if box.get("gameStatus") != 1 or utc_now() >= timestamp(game["gameTimeUTC"]):
            return "reachable (game no longer eligible for a pre-tip check)"
        counts = [
            sum(player.get("starter") in ("1", 1, True) for player in box[side].get("players", []))
            for side in ("awayTeam", "homeTeam")
        ]
        return f"reachable (pre-tip starter flags: {counts[0]} away, {counts[1]} home)"
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return f"probe unavailable ({error})"


def collect(day, *, include_started=False, use_nba_cdn=False, cdn_diagnostics=None,
            capture_schedule=None):
    warnings = []
    now = utc_now()
    scoreboard = fetch_json(f"{ESPN}/scoreboard?dates={day:%Y%m%d}")
    events = []
    for event in scoreboard["events"]:
        competition = event["competitions"][0]
        tipoff = timestamp(competition.get("date") or event["date"])
        status = event.get("status", competition.get("status", {}))["type"]
        started = status.get("state") in {"in", "post"} or (
            status.get("name") in PREGAME_STATUSES and tipoff <= now
        )
        if tipoff.astimezone(EASTERN).date() == day and (
            is_pregame(status, tipoff, now) or (include_started and started)
        ):
            season_type = (event.get("season") or {}).get("type")
            if isinstance(season_type, dict):
                season_type = season_type.get("id")
            events.append((event["id"], competition, tipoff, status, str(season_type) == "2"))

    league_injuries = optional_espn("injuries", warnings) if events else {}
    nba_games = []
    if use_nba_cdn and events:
        try:
            nba_games = _cdn_pregame_games(day)
            if cdn_diagnostics is not None:
                cdn_diagnostics.append(
                    f"reachable ({len(nba_games)} pre-tip games available for lineup fallback)"
                )
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            if cdn_diagnostics is not None:
                cdn_diagnostics.append(f"unavailable ({error}); ESPN inputs still usable")
    team_feeds = {}
    games = []
    rows = []
    for event_id, competition, tipoff, status, regular_season in events:
        matchup = {}
        players = []
        for competitor in competition["competitors"]:
            team = competitor["team"]
            team_id, abbr = str(team["id"]), team["abbreviation"]
            matchup[competitor["homeAway"]] = abbr
            if team_id not in team_feeds:
                depth = optional_espn(f"teams/{team_id}/depthcharts", warnings)
                if not depth_positions(depth):
                    warnings.append(f"{abbr} depth chart empty")
                team_feeds[team_id] = (
                    depth, optional_espn(f"teams/{team_id}/injuries", warnings)
                )
            players.append((team_id, abbr, *team_feeds[team_id]))

        summary = optional_espn(f"summary?event={event_id}", warnings)
        current_status = next(
            (item.get("status", {}).get("type", {}) for item in
             summary.get("header", {}).get("competitions", [])),
            {},
        )
        has_summary_starters = {
            team_id: any(entry.get("starter") is True for entry in lineup_entries(summary, team_id))
            for team_id, _, _, _ in players
        }
        nba_starters = {}
        if nba_games and not all(has_summary_starters.values()):
            matches = [game for game in nba_games
                       if game.get("awayTeam", {}).get("teamTricode") == _nba_team(matchup["away"])
                       and game.get("homeTeam", {}).get("teamTricode") == _nba_team(matchup["home"])
                       and timestamp(game["gameTimeUTC"]) == tipoff]
            if len(matches) == 1:
                try:
                    nba_starters = _cdn_starters(matches[0])
                except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                    if cdn_diagnostics is not None:
                        cdn_diagnostics.append(f"box score unavailable ({error})")
        game_players = []
        for team_id, abbr, depth, team_injuries in players:
            side = "awayTeam" if abbr == matchup["away"] else "homeTeam"
            starters = nba_starters.get(side, ())
            has_injuries = bool(injury_rows(league_injuries, team_id) or injury_rows(summary, team_id)
                                or team_injuries.get("injuries"))
            roster = ()
            if not depth_positions(depth) and not has_summary_starters[team_id] and (starters or has_injuries):
                roster = optional_espn(f"teams/{team_id}/roster", warnings).get("athletes", [])
            game_players.append((abbr, (team_id, summary, depth, team_injuries, league_injuries),
                                 roster, starters))
        captured = utc_now()
        pregame = is_pregame(status, tipoff, captured) and (
            not current_status or is_pregame(current_status, tipoff, captured)
        )
        if not pregame and not include_started:
            continue
        observations = [
            (abbr, player) for abbr, feeds, roster, starters in game_players
            for player in team_players(*feeds, pregame, roster=roster, nba_starters=starters)
        ]
        source = (
            "ESPN+NBA CDN" if any(player[-1] == "confirmed_nba_cdn" for _, player in observations) else "ESPN"
        )
        game_rows = [
            SnapshotRow(captured.isoformat(), day.isoformat(), str(event_id), tipoff.isoformat(), abbr,
                        *player, source, pregame, captured.replace(second=0, microsecond=0).isoformat())
            for abbr, player in observations
        ]
        if game_rows:
            games.append((str(event_id), f"{matchup['away']} @ {matchup['home']}", tipoff, pregame))
            rows.extend(game_rows)
            if capture_schedule is not None and pregame and regular_season:
                capture_schedule.append((str(event_id), day.isoformat(), captured.isoformat(),
                                         tipoff.isoformat(), matchup["home"], matchup["away"]))
        else:
            warnings.append(f"event {event_id} returned no players")
    return games, rows, warnings


def append_snapshots(archive, rows, *, capture_id=None, schedule=()):
    if not rows:
        return 0
    archive.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(archive)) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS snapshots (
                captured_at_utc TEXT NOT NULL,
                slate_date_et TEXT NOT NULL,
                espn_event_id TEXT NOT NULL,
                tipoff_utc TEXT NOT NULL,
                team_abbr TEXT NOT NULL,
                espn_athlete_id TEXT NOT NULL,
                player_name TEXT NOT NULL,
                injury_status TEXT NOT NULL,
                injury_detail TEXT NOT NULL,
                expected_role TEXT NOT NULL,
                role_confidence TEXT NOT NULL,
                source TEXT NOT NULL,
                is_pregame INTEGER NOT NULL CHECK (is_pregame IN (0, 1)),
                captured_at_bucket TEXT NOT NULL,
                PRIMARY KEY (captured_at_bucket, espn_event_id, espn_athlete_id, source)
            )
        """)
        result = connection.executemany("""
            INSERT INTO snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (captured_at_bucket, espn_event_id, espn_athlete_id, source) DO NOTHING
        """, (astuple(row) for row in rows))
        if capture_id and schedule:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS pregame_capture_schedule (
                    capture_id TEXT NOT NULL, event_id TEXT NOT NULL, slate_date TEXT NOT NULL,
                    captured_at TEXT NOT NULL, tipoff_at TEXT NOT NULL, home_team TEXT NOT NULL,
                    away_team TEXT NOT NULL, PRIMARY KEY (capture_id, event_id)
                )
            """)
            connection.executemany("""
                INSERT OR IGNORE INTO pregame_capture_schedule
                SELECT ?, ?, ?, ?, ?, ?, ? WHERE EXISTS (
                    SELECT 1 FROM snapshots WHERE espn_event_id = ? AND captured_at_utc = ?
                )
            """, ((capture_id, *item, item[0], item[2]) for item in schedule))
        return result.rowcount


def markdown_cell(value):
    return " ".join(value.split()).replace("|", r"\|")


def slate_summary(day, games, rows, warnings, probe):
    lines = [
        f"### NBA pregame lineups · {day:%Y-%m-%d} ET",
        "",
        f"Games captured: **{len(games)}** · Player rows: **{len(rows)}**",
        "",
    ]
    if games:
        lines.extend([
            "| Matchup (ET) | Projected / confirmed | Availability |",
            "| --- | ---: | --- |",
        ])
    for event_id, matchup, tipoff, pregame in games:
        game_rows = [row for row in rows if row.espn_event_id == event_id]
        starters = [row for row in game_rows if row.expected_role == "starter"]
        confirmed = sum(row.role_confidence in {"confirmed_pregame", "confirmed_nba_cdn"} for row in starters)
        flagged = []
        for label, statuses in (
            ("OUT", {"OUT"}), ("Q", {"QUESTIONABLE"}), ("DTD", {"DAY_TO_DAY"}), ("D", {"DOUBTFUL"})
        ):
            names = [f"{row.player_name} ({row.team_abbr})" for row in game_rows if row.injury_status in statuses]
            if names:
                flagged.append(f"**{label}** {', '.join(names)}")
        suffix = "" if pregame else " · post-tip"
        lines.append(
            f"| {matchup} · {tipoff.astimezone(EASTERN):%I:%M %p}{suffix} "
            f"| {len(starters) - confirmed} / {confirmed} | {markdown_cell(' · '.join(flagged)) or '—'} |"
        )
    lines.extend(["", f"- ESPN: {'partial data' if warnings else 'reachable'}", f"- NBA CDN: {probe}"])
    lines.extend(f"  - ESPN feed: {warning}" for warning in warnings)
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="Eastern slate date in YYYY-MM-DD format")
    parser.add_argument("--dry-run", action="store_true", help="Print the summary without opening SQLite")
    parser.add_argument("--include-started", action="store_true", help="Include post-tip snapshots")
    parser.add_argument("--probe-nba-cdn", action="store_true", help="Log NBA CDN pre-tip data availability")
    parser.add_argument("--use-nba-cdn", action="store_true", help="Use official NBA pre-tip starter flags when available")
    parser.add_argument("--capture-id", help="Unique workflow attempt for same-sweep schedule handoff")
    parser.add_argument("--archive", type=Path, default=Path("nba_pregame_lineups.sqlite"))
    args = parser.parse_args(argv)
    try:
        day = slate_date(utc_now(), args.date)
    except ValueError:
        parser.error("--date must be a real date in YYYY-MM-DD format")
    cdn_diagnostics = []
    capture_schedule = []
    try:
        games, rows, warnings = collect(
            day, include_started=args.include_started, use_nba_cdn=args.use_nba_cdn,
            cdn_diagnostics=cdn_diagnostics, capture_schedule=capture_schedule,
        )
    except FETCH_ERRORS as error:
        print(f"### NBA pregame lineups · {day} ET\n\n- ESPN scoreboard unavailable ({error})")
        return 1
    probe = ("; ".join(cdn_diagnostics) or "no eligible ESPN slate games") if args.use_nba_cdn else (
        probe_nba_cdn(day) if args.probe_nba_cdn else "skipped"
    )
    print(slate_summary(day, games, rows, warnings, probe))
    if args.dry_run:
        print("\nDry run. SQLite writes skipped.")
    else:
        written = append_snapshots(args.archive, rows, capture_id=args.capture_id, schedule=capture_schedule)
        print(f"\nArchive rows appended: {written}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
