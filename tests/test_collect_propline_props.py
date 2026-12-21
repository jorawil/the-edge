"""Fixtures follow PropLine's documented bulk odds response shape."""
from datetime import datetime, timezone

from scripts import collect_propline_props as props


def _market(key="player_assists", line_type="main", point=6.5):
    return {"key": key, "line_type": line_type, "outcomes": [
        {"name": side, "description": "Example Player", "point": point, "price": -110}
        for side in ("Over", "Under")
    ]}


def test_main_lines_preferred_and_milestones_rejected():
    now = datetime(2026, 12, 17, 20, tzinfo=timezone.utc)
    start = now.replace(hour=23).isoformat()
    row = {"event_id": "77", "scheduled_start_utc": start, "home_team": "IND", "away_team": "BOS"}
    schedule = [(row, {"home": {"indianapacers"}, "away": {"bostonceltics"}})]
    milestone = _market(point=7)
    milestone["outcomes"][0]["name"] = "7+"
    payload = [{"commence_time": start, "home_team": "Indiana Pacers", "away_team": "Boston Celtics",
                "bookmakers": [
                    {"key": "draftkings", "markets": [_market()]},
                    {"key": "fanduel", "markets": [_market(point=7.5), _market(line_type="alternate"),
                                                  _market(key="player_assists_alternate"), milestone]},
                    {"key": "betmgm", "markets": [_market()]},
                    {"key": "prizepicks", "markets": [_market()]},
                ]}]
    rows = props.parse_odds(payload, "nba", schedule, now)
    assert {(row["book"], row["line"]) for row in rows} == {
        ("draftkings", 6.5), ("fanduel", 7.5), ("betmgm", 6.5),
    }
    assert props.preferred_book(rows)["book"] == "fanduel"
    assert props.preferred_book([r for r in rows if r["book"] == "betmgm"])["book"] == "betmgm"
    payload[0]["live"] = True
    assert props.parse_odds(payload, "nba", schedule, now) == []


def test_missing_key_does_not_fetch(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("PROPLINE_API_KEY", raising=False)

    def fail(*args):
        raise AssertionError("must not call the network without a key")

    monkeypatch.setattr(props, "fetch_json", fail)
    assert props.collect(tmp_path, "nba") == []
    assert not (tmp_path / props.ARCHIVE).exists()
    assert "unset" in capsys.readouterr().out


def test_retries_merge_two_sports_without_replacing_saved_quotes(tmp_path):
    now = datetime(2026, 12, 17, 20, tzinfo=timezone.utc)
    base = {"event_id": "7", "player": "Example Player", "market": "AST",
            "book": "fanduel", "line": 6.5, "captured_at": now.isoformat(),
            "start_at": now.replace(hour=23).isoformat(), "league": "nba"}
    nfl = {**base, "event_id": "8", "league": "nfl", "market": "PASS_YDS"}
    late = {**base, "captured_at": base["start_at"]}
    props.merge_props(tmp_path, [base, late], observed=now)
    props.merge_props(tmp_path, [nfl, base], observed=now)
    assert props.load_props(tmp_path) == [base, nfl]


def test_rate_limit_skips_without_logging_key_or_repeating_request(tmp_path, monkeypatch, capsys):
    from urllib.error import HTTPError

    monkeypatch.setenv("PROPLINE_API_KEY", "test-key-not-a-real-secret")
    monkeypatch.setattr(props, "_pregame_schedule", lambda *args: [object()])
    calls = []

    class Limited:
        def open(self, request, timeout):
            calls.append(request)
            raise HTTPError(request.full_url, 429, "rate limit", {"Retry-After": "60"}, None)

    monkeypatch.setattr(props, "build_opener", lambda *args: Limited())
    assert props.collect(tmp_path, "nba") == []
    assert len(calls) == 1
    assert "test-key" not in calls[0].full_url
    assert calls[0].get_header("X-api-key") == "test-key-not-a-real-secret"
    output = capsys.readouterr().out
    assert "Retry-After: 60" in output and "test-key" not in output
