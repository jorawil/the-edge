"""Archive two-sided, pregame PropLine sportsbook main lines (no results calls)."""
import argparse
import gzip
import json
import math
import os
import re
import unicodedata
from datetime import date, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

if __package__:
    from .collect_espn_game_lines import (
        EASTERN, SITE, SPORT_PATHS, _dict, _list, _record, _time, _utc_now, fetch_json,
    )
else:
    from collect_espn_game_lines import (
        EASTERN, SITE, SPORT_PATHS, _dict, _list, _record, _time, _utc_now, fetch_json,
    )

ARCHIVE = Path("forecasts/propline_props.json.gz")
SPORTS = {"nba": "basketball_nba", "nfl": "football_nfl"}
# PA and RA are standard compatibility names; the public PropLine reference
# does not currently list them. Missing markets are never synthesized.
MARKETS = {
    "nba": {"player_points_rebounds_assists": "PRA", "player_points_assists": "PA",
            "player_rebounds_assists": "RA", "player_rebounds": "REB",
            "player_assists": "AST", "player_points": "PTS"},
    "nfl": {"player_rush_reception_yds": "RUSH+REC", "player_rush_yds": "RUSH_YDS",
            "player_reception_yds": "REC_YDS", "player_pass_yds": "PASS_YDS"},
}
BOOKS = ("fanduel", "draftkings", "betmgm", "caesars", "betrivers", "fanatics", "hardrockbet")


class NoRedirect(HTTPRedirectHandler):
    """Do not send the secret to a redirected host."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def normalize_name(name):
    return "".join(c for c in unicodedata.normalize("NFKD", str(name or "")).casefold()
                   if c.isascii() and c.isalnum())


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _pregame_schedule(league, day, observed):
    data = fetch_json(f"{SITE}/{SPORT_PATHS[league]}/{league}/scoreboard?dates={day:%Y%m%d}")
    results = []
    for event in map(_dict, _list(_dict(data).get("events"))):
        for comp in map(_dict, _list(event.get("competitions"))):
            row = _record(league, event, comp, day, observed)
            if not row:
                continue
            names = {}
            for team_row in map(_dict, _list(comp.get("competitors"))):
                team = _dict(team_row.get("team"))
                names[team_row.get("homeAway")] = {
                    normalize_name(team.get(field))
                    for field in ("displayName", "shortDisplayName", "abbreviation")
                } - {""}
            if names.get("home") and names.get("away"):
                results.append((row, names))
            break
    return results


def _match_event(event, schedule, observed):
    start = _time(event.get("commence_time"))
    if not start or start <= observed or event.get("live") or event.get("completed"):
        return None
    home, away = (normalize_name(event.get(k)) for k in ("home_team", "away_team"))
    matches = [row for row, names in schedule
               if (home in names["home"] and away in names["away"]
                   and _time(row["scheduled_start_utc"]) == start)]
    return matches[0] if len(matches) == 1 else None


def _main_market(market):
    # Real bulk market rows explicitly classify main/alternate/milestone.
    return (market.get("line_type") == "main" and not market.get("period")
            and not re.search(r"alternate|\balt\b|\d\+", str(market.get("description", "")), re.I))


def parse_odds(payload, league, schedule, observed):
    """Return real offers only; ambiguous same-book main lines are dropped."""
    rows = []
    for event in map(_dict, _list(payload)):
        if event.get("sport_key", SPORTS[league]) != SPORTS[league]:
            continue
        game = _match_event(event, schedule, observed)
        if not game:
            continue
        offers = {}
        for book in map(_dict, _list(event.get("bookmakers"))):
            book_key = book.get("key")
            if book_key not in BOOKS:
                continue
            for market in map(_dict, _list(book.get("markets"))):
                stat = MARKETS[league].get(str(market.get("key")))
                if not stat or not _main_market(market):
                    continue
                for outcome in map(_dict, _list(market.get("outcomes"))):
                    side = str(outcome.get("name", "")).strip().lower()
                    name = str(outcome.get("description") or "").strip()
                    name_key = normalize_name(name)
                    point, price = (_number(outcome.get(k)) for k in ("point", "price"))
                    updated = _time(outcome.get("last_update") or market.get("last_update")
                                    or book.get("last_update"))
                    if (side not in ("over", "under") or not name_key or point is None
                            or price is None or abs(price) < 100
                            or outcome.get("line_type", "main") != "main"
                            or (updated and updated > observed)):
                        continue
                    lines = offers.setdefault((book_key, name_key, stat), {})
                    entry = lines.setdefault(point, {"player": name})
                    entry.setdefault(side, set()).add(price)
        for (book, _, stat), points in offers.items():
            paired = [(line, legs) for line, legs in points.items()
                      if len(legs.get("over", ())) == len(legs.get("under", ())) == 1]
            if len(paired) != 1:
                continue
            line, legs = paired[0]
            rows.append({
                "league": league, "event_id": game["event_id"], "player": legs["player"],
                "player_id": "", "team": "", "market": stat, "line": line, "book": book,
                "over_price": next(iter(legs["over"])), "under_price": next(iter(legs["under"])),
                "captured_at": observed.isoformat(), "start_at": game["scheduled_start_utc"],
                "home_team": game["home_team"], "away_team": game["away_team"],
            })
    return rows


def preferred_book(rows):
    """Prefer FD, then DK, then the first quoted allowlisted US sportsbook."""
    return min(rows, key=lambda row: BOOKS.index(row["book"]), default=None)


def load_props(root):
    try:
        with gzip.open(Path(root) / ARCHIVE, "rt", encoding="utf-8") as stream:
            raw = json.load(stream)
    except (OSError, ValueError, EOFError):
        return []
    return [r for r in _list(raw) if isinstance(r, dict)]


def merge_props(root, rows, *, observed=None):
    root = Path(root)
    observed = observed or _utc_now()
    cutoff = observed - timedelta(days=21)
    unique = {}
    for row in [*load_props(root), *rows]:
        captured = _time(row.get("captured_at"))
        start = _time(row.get("start_at"))
        if not captured or not start or not cutoff <= captured < start or captured > observed:
            continue
        key = (row["league"], row["event_id"], normalize_name(row["player"]),
               row["market"], row["book"], row["captured_at"])
        unique[key] = row
    if not unique:
        return
    file = root / ARCHIVE
    file.parent.mkdir(parents=True, exist_ok=True)
    pending = file.with_suffix(".tmp")
    with pending.open("wb") as output, gzip.GzipFile(filename="", mode="wb", fileobj=output, mtime=0) as stream:
        stream.write((json.dumps([unique[k] for k in sorted(unique)],
                                 separators=(",", ":")) + "\n").encode("utf-8"))
    pending.replace(file)


def collect(root, league, day=None):
    key = os.environ.get("PROPLINE_API_KEY", "").strip()
    if not key:
        print("PropLine: PROPLINE_API_KEY unset; skipping.")
        return []
    observed = _utc_now()
    try:
        schedule = _pregame_schedule(league, day or observed.astimezone(EASTERN).date(), observed)
        if not schedule:
            return []
        url = f"https://api.prop-line.com/v1/sports/{SPORTS[league]}/odds?" + urlencode({
            "oddsFormat": "american", "markets": ",".join(MARKETS[league]),
            "bookmakers": ",".join(BOOKS),
        })
        req = Request(url, headers={"X-API-Key": key, "Accept-Encoding": "gzip"})
        with build_opener(NoRedirect()).open(req, timeout=20) as response:
            observed = _utc_now()
            payload = response.read()
            if response.headers.get("Content-Encoding", "").lower() == "gzip":
                payload = gzip.decompress(payload)
        rows = parse_odds(json.loads(payload), league, schedule, observed)
        if rows:
            merge_props(root, rows, observed=observed)
        print(f"PropLine: archived {len(rows)} {league.upper()} main lines.")
        return rows
    except HTTPError as exc:
        if exc.code == 429:
            retry = str(exc.headers.get("Retry-After", "")).strip()
            # Skip this sweep rather than sleeping in the workflow or retrying
            # before the provider's quota window opens. Never log raw headers.
            delay = f" (Retry-After: {retry} seconds)" if retry.isascii() and retry.isdecimal() else ""
            print(f"PropLine: throttled{delay}; no retry in this sweep.")
        else:
            print(f"PropLine: HTTP {exc.code}; retaining prior lines.")
    except (OSError, ValueError, TypeError, KeyError, EOFError):
        print("PropLine: data unavailable; retaining prior lines.")
    return []


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--league", choices=SPORTS)
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--merge-from", type=Path)
    args = parser.parse_args(argv)
    if args.merge_from:
        merge_props(args.root, load_props(args.merge_from))
    elif args.league:
        collect(args.root, args.league, args.date)
    else:
        parser.error("specify --league or --merge-from")


if __name__ == "__main__":
    main()
