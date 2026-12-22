"""Collect event-scoped NFL OUT, inactive, and IR exclusions for the mobile report."""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
ESPN_NFL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl"
SNAPSHOT = Path("forecasts/nfl_pregame_inactives.json")
OUT_STATUSES = {"O", "OUT", "INACTIVE", "IR", "I R", "INJURED RESERVE"}


@dataclass(frozen=True)
class Game:
    event_id: str
    kickoff: datetime
    teams: dict[str, str]  # ESPN team ID -> archive team abbreviation
    started: bool


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _items(value):
    return value if isinstance(value, list) else []


def _id(value):
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        return str(value) if re.fullmatch(r"[0-9]+", str(value)) else ""
    return ""


def _time(value):
    if not isinstance(value, str):
        return None
    try:
        utc = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return utc.astimezone(timezone.utc) if utc.tzinfo is not None else None
    except ValueError:
        return None


def _fetch_json(endpoint, params):
    request = Request(f"{ESPN_NFL}/{endpoint}?{urlencode(params)}",
                      headers={"User-Agent": "the-edge NFL pregame report"})
    with urlopen(request, timeout=5) as response:
        body = json.load(response)
    if not isinstance(body, dict):
        raise ValueError("ESPN response was not a JSON object")
    return body


def parse_scoreboard(payload, day, now):
    if not isinstance(payload.get("events"), list):
        raise ValueError("ESPN scoreboard is missing its events list")
    games = {}
    for event in payload["events"]:
        event = _mapping(event)
        event_id = _id(event.get("id"))
        competition = next(
            (item for item in _items(event.get("competitions"))
             if _id(_mapping(item).get("id")) == event_id), {},
        )
        kickoff = _time(competition.get("date") or event.get("date"))
        if not event_id or kickoff is None or kickoff.astimezone(EASTERN).date() != day:
            continue
        teams = {}
        for item in _items(competition.get("competitors")):
            team = _mapping(_mapping(item).get("team"))
            identifier = _id(team.get("id"))
            code = str(team.get("abbreviation") or "").upper()
            if identifier and re.fullmatch(r"[A-Z]{2,4}", code):
                teams[identifier] = code
        status = _mapping(_mapping(event.get("status")).get("type"))
        if len(teams) != 2 or len(set(teams.values())) != 2:
            continue
        if status.get("name") in {"STATUS_CANCELED", "STATUS_POSTPONED"}:
            continue
        games[event_id] = Game(
            event_id, kickoff, teams,
            kickoff <= now or status.get("state") in {"in", "post"},
        )
    return games


def _status(value):
    value = re.sub(r"[^A-Z0-9]+", " ", str(value or "").upper()).strip()
    return value.removeprefix("INJURY STATUS ")


def _is_out(row):
    primary = _mapping(row.get("type"))
    fantasy = _mapping(_mapping(row.get("details")).get("fantasyStatus"))
    official = {_status(value) for value in (
        row.get("status"), primary.get("name"), primary.get("description"),
        primary.get("abbreviation"),
    )}
    if official & OUT_STATUSES:
        return True
    # A stale fantasy indicator must not overrule an explicit current
    # questionable/active designation. Explicit game inactives still win.
    if official & {"ACTIVE", "AVAILABLE", "A", "QUESTIONABLE", "Q",
                   "DOUBTFUL", "D", "PROBABLE", "P", "DAY TO DAY"}:
        return False
    return any(_status(value) in OUT_STATUSES for value in (
        fantasy.get("description"), fantasy.get("abbreviation"),
        fantasy.get("displayDescription"),
    ))


def _athlete_id(row):
    return _id(_mapping(row.get("athlete")).get("id") or row.get("athleteId") or row.get("id"))


def parse_summary(payload, game, now):
    """Translate identified team injury lists and explicit event inactives.

    ESPN sometimes updates the injury feed after the game. For a started game,
    only accept dated injury records from before kickoff. Explicit game
    inactives are already event-scoped and can be used without a timestamp.
    Missing team groups are not evidence that a previous exclusion cleared.
    """
    header = _mapping(payload.get("header"))
    if _id(header.get("id")) != game.event_id:
        raise ValueError("ESPN summary event ID did not match the scoreboard")
    competition = next(
        (item for item in _items(header.get("competitions"))
         if _id(_mapping(item).get("id")) == game.event_id), {},
    )
    members = {
        _id(_mapping(_mapping(row).get("team")).get("id"))
        for row in _items(competition.get("competitors"))
    }
    if members != set(game.teams):
        raise ValueError("ESPN summary teams did not match the scoreboard")

    def team_code(group):
        team = _mapping(group.get("team"))
        identifier = _id(team.get("id") or group.get("teamId"))
        code = game.teams.get(identifier)
        abbreviation = team.get("abbreviation")
        if abbreviation and str(abbreviation).upper() != code:
            return None
        return code

    by_team = {}
    positions = {}

    def record_position(team, athlete, row):
        person = _mapping(row.get("athlete")) or row
        role = str(_mapping(person.get("position")).get("abbreviation") or "").upper()
        if re.fullmatch(r"[A-Z]{1,4}", role):
            positions.setdefault(team, {})[athlete] = role

    for group in _items(payload.get("injuries")):
        group = _mapping(group)
        team = team_code(group)
        if team is None or not isinstance(group.get("injuries"), list):
            continue
        by_team.setdefault(team, set())
        latest = {}
        for row in group["injuries"]:
            row = _mapping(row)
            athlete = _athlete_id(row)
            reported = _time(row.get("date"))
            if not athlete or (reported is not None and reported > now):
                continue
            if game.started and (reported is None or reported >= game.kickoff):
                continue
            key = (reported is not None, reported, _is_out(row))
            if athlete not in latest or key > latest[athlete]:
                latest[athlete] = key
                record_position(team, athlete, row)
        by_team[team].update(athlete for athlete, key in latest.items() if key[2])

    event_inactives = (
        payload.get("inactives"), _mapping(payload.get("gameInfo")).get("inactives"),
        competition.get("inactives"),
    )
    for groups in event_inactives:
        for entry in _items(groups):
            entry = _mapping(entry)
            team = team_code(entry)
            if team is None:
                continue
            grouped = next(
                (entry[key] for key in ("inactives", "athletes", "players")
                 if isinstance(entry.get(key), list)), [entry],
            )
            target = by_team.setdefault(team, set())
            for row in grouped:
                row = _mapping(row)
                if athlete := _athlete_id(row):
                    target.add(athlete)
                    record_position(team, athlete, row)
    if not by_team:
        raise ValueError("ESPN summary did not provide any recognized team status lists")
    return (
        {team: sorted(ids) for team, ids in by_team.items()},
        {team: {athlete: role for athlete, role in roles.items() if athlete in by_team[team]}
         for team, roles in positions.items()},
    )


def _read_previous(path, slate):
    try:
        prior = _mapping(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}, {}
    if prior.get("slate_date_et") != slate:
        return {}, {}
    events = {
        event: {team: sorted({identifier for item in ids if (identifier := _id(item))})
                for team, ids in _mapping(teams).items() if isinstance(ids, list)}
        for event, teams in _mapping(prior.get("events")).items() if _id(event)
    }
    roles = {
        event: {team: {athlete: role for athlete, role in _mapping(players).items()
                       if athlete in events[event].get(team, ()) and isinstance(role, str)}
                for team, players in _mapping(teams).items()}
        for event, teams in _mapping(prior.get("excluded_positions")).items() if event in events
    }
    return events, roles


def collect(root, day, now, *, dry_run=False):
    path = Path(root) / SNAPSHOT
    slate = day.isoformat()
    previous, previous_positions = _read_previous(path, slate)
    games = parse_scoreboard(_fetch_json("scoreboard", {"dates": day.strftime("%Y%m%d")}), day, now)

    def get_exclusions(game):
        try:
            raw = _fetch_json("summary", {"event": game.event_id})
            exclusions, positions = parse_summary(raw, game, now)
            return game.event_id, exclusions, positions, None
        except (OSError, ValueError, HTTPException) as exc:
            return game.event_id, {}, {}, str(exc)

    updated = dict(previous)
    updated_positions = dict(previous_positions)
    failures = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        for event, latest, positions, error in pool.map(get_exclusions, games.values()):
            if error:
                failures += 1
                print(f"ESPN summary {event} unavailable; keeping prior data: {error}", file=sys.stderr)
                continue
            teams = {team: ids for team, ids in previous.get(event, {}).items()
                     if team in games[event].teams.values()}
            old_roles = previous_positions.get(event, {})
            roles = {team: dict(values) for team, values in old_roles.items() if team in teams}
            for team, ids in latest.items():
                if games[event].started:
                    ids = sorted(set(teams.get(team, ())) | set(ids))
                teams[team] = ids
                known_roles = {**old_roles.get(team, {}), **positions.get(team, {})}
                roles[team] = {athlete: known_roles[athlete] for athlete in ids if athlete in known_roles}
            updated[event] = teams
            updated_positions[event] = roles
    snapshot = {"slate_date_et": slate, "events": updated, "excluded_positions": updated_positions}
    if not dry_run and (not games or failures < len(games)):
        path.parent.mkdir(parents=True, exist_ok=True)
        # A sorted, timestamp-free artifact is identical when nothing changed.
        with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as fp:
            temporary = Path(fp.name)
            json.dump(snapshot, fp, indent=2, sort_keys=True)
            fp.write("\n")
        temporary.replace(path)
    return snapshot, len(games), failures


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--date", type=date.fromisoformat, help="Eastern slate date")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and summarize without writing")
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    day = args.date or now.astimezone(EASTERN).date()
    try:
        snapshot, games, failures = collect(args.root, day, now, dry_run=args.dry_run)
    except (OSError, ValueError, HTTPException) as exc:
        print(f"ESPN scoreboard or snapshot unavailable; no exclusions published: {exc}", file=sys.stderr)
        return 1
    count = sum(len(ids) for teams in snapshot["events"].values() for ids in teams.values())
    print(f"NFL pregame statuses · {day} ET")
    print(f"ESPN games: {games} · Summary failures: {failures} · OUT exclusions: {count}")
    return 1 if games and failures == games else 0


if __name__ == "__main__":
    raise SystemExit(main())
