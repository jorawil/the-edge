import json
from datetime import datetime, timezone

from scripts import collect_espn_game_lines as collector


DAY = datetime(2026, 12, 10, 20, tzinfo=timezone.utc).date()
START = "2026-12-11T01:15Z"
PRE = {"type": {"state": "pre", "name": "STATUS_SCHEDULED", "completed": False}}
POST = {"type": {"state": "post", "name": "STATUS_FINAL", "completed": True}}


def _event(odds=None, status=PRE):
    return {
        "id": "401873109", "date": START, "status": status,
        "competitions": [{
            "date": START,
            "odds": odds,
            "competitors": [{"homeAway": "home", "team": {"abbreviation": "NE"}},
                            {"homeAway": "away", "team": {"abbreviation": "MIN"}}],
        }],
    }


def test_scoreboard_closing_fields_ignore_open_and_american_prices():
    # This structure is exposed by both the NBA and NFL live scoreboards.
    offer = {
        "provider": {"name": "DraftKings"}, "details": "MIN -4.5",
        "spread": 4.5, "overUnder": 40.5,
        "pointSpread": {"home": {"open": {"line": "-4.5", "odds": "-110"},
                                 "close": {"line": "+4.5", "odds": "-106"}},
                        "away": {"close": {"line": "-4.5", "odds": "-114"}}},
        "total": {"over": {"close": {"line": "o40.5", "odds": "-110"}},
                  "under": {"close": {"line": "u40.5", "odds": "-110"}}},
    }
    assert collector.parse_odds([offer], "NE", "MIN") == {
        "spread": (4.5, "DraftKings"), "total": (40.5, "DraftKings"),
    }


def test_core_favorite_team_sign_and_no_guessing():
    provider = {"name": "DraftKings", "priority": 1}
    detail = {"provider": provider, "details": "MIN -4.5", "spread": -4.5, "overUnder": 40.5}
    assert collector.parse_odds([detail], "NE", "MIN")["spread"] == (4.5, "DraftKings")
    assert collector.parse_odds([detail], "MIN", "NE")["spread"] == (-4.5, "DraftKings")
    flags = {"provider": provider, "spread": 2, "homeTeamOdds": {"favorite": True, "spreadOdds": -110}}
    assert collector.parse_odds([flags], "NE", "MIN")["spread"] == (-2, "DraftKings")
    assert collector.parse_odds([{"spread": -4.5, "overUnder": "N/A"}], "NE", "MIN") == {}
    assert collector.parse_odds([{"details": "PICK'EM"}], "NE", "MIN")["spread"][0] == 0.0
    assert collector.parse_odds([{"pointSpread": {"home": {"close": {"line": "+3.5"}},
                                                 "away": {"close": {"line": "-4.5"}}}}],
                                "NE", "MIN") == {}


def test_explicit_consensus_preferred_when_available():
    main = {"provider": {"name": "DraftKings", "priority": 1}, "details": "NE -3.5", "overUnder": 45}
    consensus = {"provider": {"name": "ESPN Consensus", "priority": 6}, "details": "NE -4.5"}
    assert collector.parse_odds([main, consensus], "NE", "MIN") == {
        "spread": (-4.5, "ESPN Consensus"), "total": (45, "DraftKings"),
    }


def test_collect_partial_core_then_summary_with_independent_provenance(monkeypatch):
    call_times = iter(datetime(2026, 12, 10, 20, m, tzinfo=timezone.utc) for m in range(5))
    monkeypatch.setattr(collector, "_utc_now", lambda: next(call_times))

    def fetch(url):
        if "/scoreboard?" in url:
            return {"events": [_event([{"provider": {"name": "Book A"}, "details": "MIN -4.5"}])]}
        if url.endswith("/odds"):
            return {"items": [{"provider": {"name": "Book B"}, "spread": 4.5}]}
        return {"header": {"id": "401873109", "competitions": [{"status": PRE}]},
                "pickcenter": [{"provider": {"name": "Book C"}, "overUnder": 40.5}]}

    monkeypatch.setattr(collector, "fetch_json", fetch)
    row, = collector.collect_day("nfl", DAY)
    assert row["market_home_spread"] == 4.5
    assert row["market_total"] == 40.5
    assert row["spread_captured_at_utc"] == "2026-12-10T20:00:00+00:00"
    assert row["total_captured_at_utc"] == "2026-12-10T20:04:00+00:00"
    assert row["captured_at_utc"] == row["total_captured_at_utc"]
    assert row["spread_source"] == "scoreboard"
    assert row["total_source"] == "summary"
    assert row["provider"] == "Book A / Book C"


def test_missing_and_timeout_are_nullable_and_do_not_erase_last_good(tmp_path, monkeypatch):
    now = datetime(2026, 12, 10, 20, tzinfo=timezone.utc)
    monkeypatch.setattr(collector, "_utc_now", lambda: now)

    def fetch(url):
        if "/scoreboard?" in url:
            return {"events": [_event()]}
        raise TimeoutError("slow endpoint")

    monkeypatch.setattr(collector, "fetch_json", fetch)
    row, = collector.collect_day("nfl", DAY)
    assert row["market_home_spread"] is None and row["market_total"] is None
    assert collector.merge_records(tmp_path, [row]) == 1
    assert collector.main(["--root", str(tmp_path), "--league", "nfl", "--dry-run"]) == 0
    assert collector.load_market_lines(tmp_path)[("nfl", "401873109")]["provider"] is None
    good = dict(row, market_home_spread=4.5, market_total=40.5, provider="DraftKings")
    assert collector.merge_records(tmp_path, [good]) == 1
    now = now.replace(minute=30)
    assert collector.merge_records(tmp_path, collector.collect_day("nfl", DAY)) == 0
    saved = collector.load_market_lines(tmp_path)[("nfl", "401873109")]
    assert (saved["market_home_spread"], saved["market_total"]) == (4.5, 40.5)

    monkeypatch.setattr(collector, "fetch_json", lambda _: (_ for _ in ()).throw(TimeoutError()))
    assert collector.collect_day("nfl", DAY) == []


def test_merge_from_is_timestamp_safe_for_partial_and_post_tip_marks(tmp_path):
    dest, source = tmp_path / "dest", tmp_path / "source"
    now = datetime(2026, 12, 10, 20, tzinfo=timezone.utc)
    event = _event()
    row = collector._record("nfl", event, event["competitions"][0], DAY, now)
    earlier = dict(row, market_home_spread=4.5, market_total=40.5, provider="DraftKings")
    collector.merge_records(dest, [earlier])
    later = dict(row, captured_at_utc="2026-12-10T21:00Z", market_home_spread=3.5, provider="DraftKings")
    collector.merge_records(source, [later])
    assert collector.main(["--root", str(dest), "--merge-from", str(source)]) == 0
    result = collector.load_market_lines(dest)[("nfl", "401873109")]
    assert result["market_home_spread"] == 3.5
    assert result["market_total"] == 40.5
    assert result["spread_captured_at_utc"] > result["total_captured_at_utc"]
    assert collector.merge_records(dest, [earlier]) == 0
    assert collector.merge_records(dest, [dict(later, captured_at_utc=START)]) == 0
    assert json.loads((dest / collector.ARCHIVE).read_text())["schema_version"] == 1


def test_does_not_collect_at_tip_off_or_from_a_game_marked_final(monkeypatch):
    calls = []
    monkeypatch.setattr(collector, "fetch_json", lambda url: calls.append(url) or {"events": [_event(status=POST)]})
    monkeypatch.setattr(collector, "_utc_now", lambda: datetime(2026, 12, 10, 20, tzinfo=timezone.utc))
    assert collector.collect_day("nfl", DAY) == []
    monkeypatch.setattr(collector, "fetch_json", lambda url: calls.append(url) or {"events": [_event()]})
    monkeypatch.setattr(collector, "_utc_now", lambda: collector._time(START))
    assert collector.collect_day("nfl", DAY) == []
    assert len(calls) == 2


def test_network_reply_that_crosses_tipoff_cannot_supply_market_line(monkeypatch):
    times = iter(map(collector._time, ["2026-12-11T01:14:50Z", "2026-12-11T01:14:55Z", START]))
    monkeypatch.setattr(collector, "_utc_now", lambda: next(times))
    monkeypatch.setattr(collector, "fetch_json", lambda url: (
        {"events": [_event()]} if "/scoreboard?" in url else {"items": [{"details": "MIN -4.5"}]}
    ))
    row, = collector.collect_day("nfl", DAY)
    assert row["market_home_spread"] is None
