import json
from datetime import date, datetime, timezone
from urllib.error import URLError

import pytest

from scripts import collect_nfl_pregame as collector

DAY = date(2026, 12, 6)
PREGAME = datetime(2026, 12, 6, 17, tzinfo=timezone.utc)
LATE = datetime(2026, 12, 7, 0, 5, tzinfo=timezone.utc)
TEAMS = {"5": "CLE", "4": "CIN"}


def _competitors(teams=TEAMS):
    return [{"team": {"id": ident, "abbreviation": team}} for ident, team in teams.items()]


def _event(event_id="101", kickoff="2026-12-06T18:00Z", state="pre"):
    return {"id": event_id, "date": kickoff, "status": {"type": {"state": state}},
            "competitions": [{"id": event_id, "competitors": _competitors()}]}


def _summary(event_id="101", groups=None, **extra):
    return {"header": {"id": event_id, "competitions": [
        {"id": event_id, "competitors": _competitors()},
    ]}, "injuries": groups or [], **extra}


def _injury(athlete, status, stamp="2026-12-06T16:00Z", **extra):
    return {"athlete": {"id": athlete, "position": {"abbreviation": "QB"}},
            "date": stamp, "status": status, **extra}


def _group(rows, team_id="5", abbr="CLE"):
    return {"team": {"id": team_id, "abbreviation": abbr}, "injuries": rows}


def test_scoreboard_uses_et_slate_and_ignores_other_day_and_bad_team_identity():
    bad = _event("104")
    bad["competitions"][0]["competitors"] = _competitors({"5": "CLE"})
    response = {"events": [
        _event(), _event("102", "2026-12-07T01:20Z"), _event("103", "2026-12-07T06:00Z"), bad,
    ]}
    parsed = collector.parse_scoreboard(response, DAY, PREGAME)
    assert list(parsed) == ["101", "102"]
    assert parsed["102"].teams == TEAMS
    assert not parsed["102"].started


def test_parse_summary_excludes_only_explicit_statuses_dedupes_and_uses_latest():
    game = collector.parse_scoreboard({"events": [_event()]}, DAY, PREGAME)["101"]
    groups = [
        _group([
            _injury(10, "OUT"),
            _injury(10, "OUT"),
            _injury(20, "IR"),
            _injury(30, "Questionable"),
            _injury(40, "Probable", details={"fantasyStatus": {"abbreviation": "INACTIVE"}}),
            _injury(50, "Questionable", type={"name": "INJURY_STATUS_INACTIVE"}),
            _injury(60, "OUT", stamp="2026-12-06T15:00Z"),
            _injury(60, "Active"),
            _injury(70, "OUT", stamp="2026-12-06T18:00Z"),
        ]),
        _group([_injury(80, "OUT")], "999", "DUP"),
        _group([_injury(90, "OUT")], "4", "CLE"),  # Wrong abbreviation for CIN's ID.
    ]
    payload = _summary(groups=groups, inactives=[
        {"team": {"id": "4", "abbreviation": "CIN"},
         "athletes": [{"id": 100, "position": {"abbreviation": "RB"}}]},
    ])
    exclusions, roles = collector.parse_summary(payload, game, PREGAME)
    assert exclusions == {"CLE": ["10", "20", "40", "50"], "CIN": ["100"]}
    assert roles == {"CLE": dict.fromkeys(exclusions["CLE"], "QB"), "CIN": {"100": "RB"}}


def test_started_summary_ignores_new_in_game_injury_or_undated_listing():
    game = collector.parse_scoreboard({"events": [_event(state="post")]}, DAY, LATE)["101"]
    payload = _summary(groups=[_group([
        _injury(10, "OUT"), _injury(20, "OUT", stamp="2026-12-06T20:00Z"),
        _injury(30, "OUT", stamp=None), _injury(40, "OUT", stamp="2026-12-06T18:00Z"),
    ])], inactives=[{"teamId": "4", "players": [{"athlete": {"id": "99"}}]}])
    assert collector.parse_summary(payload, game, LATE)[0] == {"CLE": ["10"], "CIN": ["99"]}
    with pytest.raises(ValueError, match="event ID"):
        collector.parse_summary(_summary("102"), game, LATE)
    wrong = _summary(groups=[])
    wrong["header"]["competitions"][0]["competitors"] = _competitors({"5": "CLE", "6": "DAL"})
    with pytest.raises(ValueError, match="teams"):
        collector.parse_summary(wrong, game, LATE)


def test_partial_failure_preserves_previous_events_and_started_exclusions(tmp_path, monkeypatch):
    path = tmp_path / collector.SNAPSHOT
    path.parent.mkdir()
    previous = {
        "slate_date_et": str(DAY), "events": {"101": {"CLE": ["15"]}, "102": {"CIN": ["25"]}},
        "excluded_positions": {"101": {"CLE": {"15": "QB"}}, "102": {"CIN": {"25": "RB"}}},
    }
    path.write_text(json.dumps(previous))

    def fetch(endpoint, params):
        if endpoint == "scoreboard":
            assert params == {"dates": "20261206"}
            return {"events": [_event(state="post"), _event("102", "2026-12-07T01:20Z")]}
        if params["event"] == "102":
            raise URLError("timeout")
        return _summary(groups=[_group([_injury(20, "Inactive")])])

    monkeypatch.setattr(collector, "_fetch_json", fetch)
    snapshot, games, failures = collector.collect(tmp_path, DAY, LATE)
    assert (games, failures) == (2, 1)
    assert snapshot["events"] == {"101": {"CLE": ["15", "20"]}, "102": {"CIN": ["25"]}}
    assert snapshot["excluded_positions"] == {
        "101": {"CLE": {"15": "QB", "20": "QB"}}, "102": {"CIN": {"25": "RB"}},
    }
    assert json.loads(path.read_text()) == snapshot
    before = path.read_bytes()
    collector.collect(tmp_path, DAY, LATE)
    assert path.read_bytes() == before


def test_total_api_failure_or_dry_run_never_overwrites_archive(tmp_path, monkeypatch):
    path = tmp_path / collector.SNAPSHOT
    path.parent.mkdir()
    path.write_text(json.dumps({"slate_date_et": str(DAY), "events": {"101": {"CLE": ["10"]}}}))
    before = path.read_bytes()

    def scoreboard_failure(endpoint, params):
        raise URLError("scoreboard timeout")

    monkeypatch.setattr(collector, "_fetch_json", scoreboard_failure)
    assert collector.main(["--root", str(tmp_path), "--date", str(DAY)]) == 1
    assert path.read_bytes() == before

    def failed_summary(endpoint, params):
        return {"events": [_event()]} if endpoint == "scoreboard" else _summary("999")

    monkeypatch.setattr(collector, "_fetch_json", failed_summary)
    assert collector.collect(tmp_path, DAY, PREGAME)[1:] == (1, 1)
    assert path.read_bytes() == before

    def working_summary(endpoint, params):
        return {"events": [_event()]} if endpoint == "scoreboard" else _summary(
            groups=[_group([_injury(20, "OUT")])],
        )

    monkeypatch.setattr(collector, "_fetch_json", working_summary)
    snapshot, _, _ = collector.collect(tmp_path, DAY, PREGAME, dry_run=True)
    assert snapshot["events"] == {"101": {"CLE": ["20"]}}
    assert path.read_bytes() == before
