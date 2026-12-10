"""Collect ESPN-listed pregame spread/total marks without touching forecasts."""
from __future__ import annotations

import argparse
import json
import math
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ARCHIVE = Path("forecasts/espn_game_lines.json")
EASTERN = ZoneInfo("America/New_York")
SPORT_PATHS = {"nba": "basketball", "nfl": "football"}
SITE = "https://site.api.espn.com/apis/site/v2/sports"
CORE = "https://sports.core.api.espn.com/v2/sports"
MARKETS = {"spread": "market_home_spread", "total": "market_total"}
PREGAME = {"STATUS_SCHEDULED", "STATUS_PRE_GAME", "STATUS_DELAYED"}
FETCH_ERRORS = (OSError, ValueError)


def _utc_now():
    return datetime.now(timezone.utc)


def _time(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _spread(value):
    if isinstance(value, str):
        value = value.strip().upper().replace("−", "-")
        if value in {"PK", "PICK", "PICK'EM", "EVEN"}:
            return 0.0
    result = _number(value)
    return (result or 0.0) if result is not None and abs(result) < 100 else None


def _total(value):
    if isinstance(value, str):
        value = re.sub(r"^[oOuU]\s*", "", value.strip())
    result = _number(value)
    return result if result is not None and 0 < result < 500 else None


def _offer_line(offers, side):
    quote = _dict(_dict(offers).get(side))
    for key in ("current", "close"):
        if (line := _dict(quote.get(key)).get("line")) is not None:
            return line
    return quote.get("line")


def _team_code(value):
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _home_spread(offer, home, away):
    direct_home = _spread(_offer_line(offer.get("pointSpread"), "home"))
    direct_away = _spread(_offer_line(offer.get("pointSpread"), "away"))
    if direct_home is not None and direct_away is not None and direct_home != -direct_away:
        return None
    if direct_home is not None:
        return direct_home
    if direct_away is not None:
        return -direct_away if direct_away else 0.0

    # Top-level `spread` is not reliably signed across ESPN payloads.
    # Identify the team in the display line, or use explicit favorite flags.
    details = str(offer.get("details") or "").strip().replace("−", "-")
    pickem = details.upper().replace(" ", "")
    if pickem in {"PK", "PICK", "PICK'EM", "EVEN"}:
        return 0.0
    match = re.fullmatch(r"(.+?)\s*([+-]\d+(?:\.\d+)?)", details)
    if match:
        code, line = _team_code(match[1]), _spread(match[2])
        home_hint = _team_code(_dict(_dict(offer.get("homeTeamOdds")).get("team")).get("abbreviation"))
        away_hint = _team_code(_dict(_dict(offer.get("awayTeamOdds")).get("team")).get("abbreviation"))
        if line is not None:
            if code in {_team_code(home), home_hint}:
                return line
            if code in {_team_code(away), away_hint}:
                return -line if line else 0.0
    value = _spread(offer.get("spread"))
    if value == 0:
        return 0.0
    if value is None:
        return None
    home_odds = _dict(offer.get("homeTeamOdds"))
    away_odds = _dict(offer.get("awayTeamOdds"))
    home_flags = home_odds.get("favorite") is True or away_odds.get("underdog") is True
    away_flags = away_odds.get("favorite") is True or home_odds.get("underdog") is True
    if home_flags == away_flags:
        return None
    return -abs(value) if home_flags else abs(value)


def _game_total(offer):
    over = _total(_offer_line(offer.get("total"), "over"))
    under = _total(_offer_line(offer.get("total"), "under"))
    if over is not None and under is not None and over != under:
        return None
    return over or under or _total(offer.get("overUnder"))


def parse_odds(offers, home, away):
    """Return each market and its provider, preferring ESPN-listed consensus."""
    candidates = []
    for idx, offer in enumerate(_list(offers)):
        if not isinstance(offer, dict):
            continue
        metadata = _dict(offer.get("provider"))
        provider = str(metadata.get("displayName") or metadata.get("name") or "ESPN (unspecified)").strip()
        priority = _number(metadata.get("priority"))
        candidates.append((
            ("consensus" not in provider.casefold(), priority if priority is not None else math.inf, idx),
            provider, _home_spread(offer, home, away), _game_total(offer),
        ))
    results = {}
    for _, provider, spread, total in sorted(candidates):
        for market, value in (("spread", spread), ("total", total)):
            if value is not None and market not in results:
                results[market] = (value, provider)
    return results


def fetch_json(url):
    request = Request(url, headers={"User-Agent": "the-edge-espn-market-lines"})
    with urlopen(request, timeout=5) as response:
        data = json.load(response)
    if not isinstance(data, dict):
        raise ValueError("ESPN returned a non-object")
    return data


def _is_pregame(obj):
    status = _dict(_dict(_dict(obj).get("status")).get("type"))
    return (status.get("state") == "pre"
            and status.get("completed") is not True
            and status.get("name", "STATUS_SCHEDULED") in PREGAME)


def _team(competition, side):
    for competitor in _list(competition.get("competitors")):
        competitor = _dict(competitor)
        if competitor.get("homeAway") == side:
            return _team_code(_dict(competitor.get("team")).get("abbreviation"))
    return ""


def _size(value):
    return sum(value.get(field) is not None for field in MARKETS.values())


def _record(sport, event, competition, day, observed):
    event_id = str(event.get("id") or "")
    start = _time(competition.get("date") or event.get("date"))
    home, away = _team(competition, "home"), _team(competition, "away")
    if (not event_id.isascii() or not event_id.isdecimal() or not start
            or start.astimezone(EASTERN).date() != day or observed >= start
            or not (_is_pregame(event) or (not event.get("status") and _is_pregame(competition)))
            or (competition.get("status") and not _is_pregame(competition))
            or not home or not away or home == away):
        return None
    return {
        "sport": sport, "event_id": event_id, "scheduled_start_utc": start.isoformat(),
        "captured_at_utc": observed.isoformat(), "home_team": home, "away_team": away,
        "market_home_spread": None, "market_total": None, "provider": None,
    }


def _set_markets(row, markets, observed, source):
    for market, (value, provider) in markets.items():
        if row[MARKETS[market]] is None:
            row[MARKETS[market]] = value
            row[f"{market}_captured_at_utc"] = observed.isoformat()
            row[f"{market}_provider"] = provider
            row[f"{market}_source"] = source
            row["captured_at_utc"] = max(row["captured_at_utc"], observed.isoformat())
    _refresh_provider(row)


def _refresh_provider(row):
    providers = list(dict.fromkeys(row[f"{market}_provider"] for market, field in MARKETS.items()
                                   if row.get(field) is not None and row.get(f"{market}_provider")))
    row["provider"] = " / ".join(providers) or None


def _fill_missing(row, site, core):
    event_id, start = row["event_id"], _time(row["scheduled_start_utc"])
    for source, url, key in (
        ("core", f"{core}/events/{event_id}/competitions/{event_id}/odds", "items"),
        ("summary", f"{site}/summary?event={event_id}", "pickcenter"),
    ):
        if _size(row) == 2 or _utc_now() >= start:
            break
        try:
            payload = fetch_json(url)
        except FETCH_ERRORS:
            continue
        observed = _utc_now()
        if observed >= start:
            break
        if source == "summary":
            header = _dict(payload.get("header"))
            if header.get("id") is not None and str(header["id"]) != event_id:
                continue
            current = [_dict(item) for item in _list(header.get("competitions"))]
            if current and not any(
                _is_pregame(item) and _time(item.get("date") or row["scheduled_start_utc"]) == start
                for item in current
            ):
                continue
        _set_markets(row, parse_odds(payload.get(key), row["home_team"], row["away_team"]), observed, source)
    return row


def collect_day(sport, day):
    site = f"{SITE}/{SPORT_PATHS[sport]}/{sport}"
    core = f"{CORE}/{SPORT_PATHS[sport]}/leagues/{sport}"
    try:
        scoreboard = fetch_json(f"{site}/scoreboard?dates={day:%Y%m%d}")
    except FETCH_ERRORS as error:
        print(f"ESPN {sport.upper()} {day} scoreboard unavailable ({error}); keeping previous lines.")
        return []
    observed = _utc_now()
    records = []
    for value in _list(scoreboard.get("events")):
        event = _dict(value)
        for comp in _list(event.get("competitions")):
            comp = _dict(comp)
            row = _record(sport, event, comp, day, observed)
            if row is not None:
                _set_markets(row, parse_odds(comp.get("odds"), row["home_team"], row["away_team"]),
                             observed, "scoreboard")
                records.append(row)
                break
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(lambda row: _fill_missing(row, site, core), records))


def _validated(raw):
    """Reject non-pregame provenance, including independently within each market."""
    if not isinstance(raw, dict):
        return None
    row = dict(raw)
    start, captured = _time(row.get("scheduled_start_utc")), _time(row.get("captured_at_utc"))
    if (row.get("sport") not in tuple(SPORT_PATHS) or not row.get("event_id")
            or not row.get("home_team") or not row.get("away_team") or row["home_team"] == row["away_team"]
            or not start or not captured or captured >= start):
        return None
    row["event_id"] = str(row["event_id"])
    row["scheduled_start_utc"], row["captured_at_utc"] = start.isoformat(), captured.isoformat()
    for market, field in MARKETS.items():
        mark = _spread(row.get(field)) if market == "spread" else _total(row.get(field))
        timestamp_key = f"{market}_captured_at_utc"
        market_time = _time(row.get(timestamp_key) or row["captured_at_utc"])
        if mark is None or not market_time or not market_time <= captured < start:
            row[field] = None
            for key in ("captured_at_utc", "provider", "source"):
                row.pop(f"{market}_{key}", None)
        else:
            row[field], row[timestamp_key] = mark, market_time.isoformat()
            row.setdefault(f"{market}_provider", row.get("provider"))
    _refresh_provider(row)
    return row


def _load(root, *, strict):
    try:
        data = json.loads((Path(root) / ARCHIVE).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("lines"), list):
            raise ValueError("Unrecognized ESPN game-lines archive")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}
    rows = {}
    for value in data["lines"]:
        row = _validated(value)
        if row is not None:
            key = row["sport"], row["event_id"]
            rows[key] = _merge(rows.get(key), row)
    return rows


def load_market_lines(root):
    """Return pregame marks keyed by (league, ESPN event id); missing is empty."""
    return _load(root, strict=False)


def _merge(previous, update):
    if previous is None:
        return update
    if any(previous[field] != update[field] for field in ("scheduled_start_utc", "home_team", "away_team")):
        # Do not combine stale lines from a changed matchup/tipoff.
        return max((previous, update), key=lambda row: row["captured_at_utc"])
    row = dict(previous)
    for market, field in MARKETS.items():
        timestamp = f"{market}_captured_at_utc"
        if (update[field] is not None
                and (previous[field] is None or update[timestamp] > previous[timestamp])):
            row[field] = update[field]
            for suffix in ("captured_at_utc", "provider", "source"):
                key = f"{market}_{suffix}"
                if key in update:
                    row[key] = update[key]
                else:
                    row.pop(key, None)
    market_times = [row[f"{market}_captured_at_utc"] for market, field in MARKETS.items()
                    if row[field] is not None]
    if market_times:
        row["captured_at_utc"] = max(market_times)
    _refresh_provider(row)
    return row


def merge_records(root, updates):
    root = Path(root)
    archive = root / ARCHIVE
    rows = _load(root, strict=True)
    changed = 0
    for value in updates:
        update = _validated(value)
        if update is None:
            continue
        key = update["sport"], update["event_id"]
        previous = rows.get(key)
        merged = _merge(previous, update)
        if merged != previous:
            rows[key] = merged
            changed += 1
    if changed:
        archive.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=archive.parent, prefix=".espn-game-lines-", mode="w",
                                         encoding="utf-8", delete=False) as file:
            path = Path(file.name)
            try:
                data = {"schema_version": 1, "lines": [rows[key] for key in sorted(rows)]}
                json.dump(data, file, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
                file.write("\n")
                file.close()
                path.replace(archive)
            finally:
                path.unlink(missing_ok=True)
    return changed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--days", type=int, choices=range(1, 8), default=1)
    parser.add_argument("--league", choices=tuple(SPORT_PATHS))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--merge-from", type=Path)
    args = parser.parse_args(argv)
    if args.merge_from:
        rows = _load(args.merge_from, strict=True).values()
    else:
        day = args.date or _utc_now().astimezone(EASTERN).date()
        # Historic scoreboards may list closing lines but are not pregame observations.
        if day < _utc_now().astimezone(EASTERN).date():
            print(f"{day} ET has passed; no postgame odds captured.")
            return 0
        rows = [row for sport in ([args.league] if args.league else SPORT_PATHS)
                for offset in range(args.days) for row in collect_day(sport, day + timedelta(days=offset))]
    print(f"ESPN game lines: {len(rows)} games, {sum(row['market_home_spread'] is not None for row in rows)} spreads, "
          f"{sum(row['market_total'] is not None for row in rows)} totals (missing: N/A).")
    if not args.dry_run:
        print(f"Archive records changed: {merge_records(args.root, rows)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
