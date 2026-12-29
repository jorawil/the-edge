import gzip
import io
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError

import pytest

from scripts import export_daily_reports as exporter
from scripts.export_daily_reports import export_reports


def _write_archive(root, relative, schema, tables):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    db = path.with_suffix(".sqlite")
    with sqlite3.connect(db) as connection:
        connection.executescript(schema)
        for table, rows in tables.items():
            if rows:
                columns = len(rows[0])
                connection.executemany(
                    f"INSERT INTO {table} VALUES ({','.join('?' for _ in range(columns))})",
                    rows,
                )
    with db.open("rb") as source, gzip.open(path, "wb") as target:
        target.write(source.read())
    db.unlink()


def _forecast(event_id, player_id, name, team, market, value, version, stamp,
              opportunity=30, payload=None, sport="nba", start="2026-12-05T23:00:00Z"):
    return (
        sport, event_id, start, player_id, name, team, market, value, opportunity,
        version, stamp, stamp, json.dumps(payload or {}),
    )


def _game(sport, event_id, home, away, spread, total, stamp,
          start="2026-12-05T23:00:00Z"):
    return (
        sport, event_id, home, away, start, spread, total, "game-outcomes-v1",
        stamp,
    )


@pytest.mark.parametrize("reverse_archive_order", [False, True])
def test_daily_markdown_uses_pregame_v3_excludes_out_and_lists_nfl(
    tmp_path, monkeypatch, reverse_archive_order,
):
    charts = {
        "hom": {
            "qb": [
                {"id": "ir", "injuries": [{"status": "Injured Reserve"}]},
                {"id": "qb"},
                {"id": "backup"},
            ],
            "rb": [{"id": "rb1"}, {"id": "rb2"}, {"id": "out-rb", "injuries": [{"status": "Out"}]}],
            "wr1": [{"id": "wr", "injuries": [
                {"date": "2026-12-03T18:00Z", "status": "Out"},
                {"date": "2026-12-05T16:00Z", "status": "Questionable"},
            ]}],
        },
        "awy": {"qb": [{"id": "qb-away"}], "rb": [{"id": "rb"}]},
    }

    def fetch(request, *, timeout):
        team = request.full_url.split("/")[-2]
        assert timeout == 4
        positions = {slot: {"athletes": rows} for slot, rows in charts[team].items()}
        return io.BytesIO(json.dumps({"depthchart": [{"positions": positions}]}).encode())

    monkeypatch.setattr(exporter, "urlopen", fetch)
    monkeypatch.setattr(exporter, "weather_observations_for_games",
                        lambda games: {"nfl1": ("⚠️ WIND 28mph / RAIN", -4.5)})
    forecast_schema = """
    CREATE TABLE forecast_snapshots (
        sport TEXT, event_id TEXT, event_start TEXT, player_id TEXT, player_name TEXT,
        team TEXT, market TEXT, projected_value REAL, projected_opportunity REAL,
        model_version TEXT, projection_at TEXT, archived_at TEXT, payload_json TEXT
    );
    """
    v2_rows = []
    v3_rows = []
    for market, value in (("PTS", 27), ("REB", 6), ("AST", 5), ("PRA", 38)):
        v2_rows.append(_forecast("nba1", "1", "Starter A", "HOM", market, value,
                                 f"opportunity-rate-v2:nba:{market}:test", "2026-12-05T15:00:00Z"))
        v3_rows.append(_forecast("nba1", "1", "Starter A", "HOM", market, value - 1,
                                 "opportunity-rate-v3", "2026-12-05T15:30:00Z"))
    v3_rows.append(_forecast(
        "nba1", "1", "Starter A", "HOM", "PTS", 31, "opportunity-rate-v3-pregame",
        "2026-12-05T16:30:00Z", payload={"role_metadata": {
            "is_role_flip": True, "historical_role": "bench",
            "pregame_expected_role": "starter",
        }},
    ))
    # 3PM stores availability but does not apply the model's role override.
    # Its later metadata must not erase the flip in the displayed PTS row.
    v3_rows.append(_forecast(
        "nba1", "1", "Starter A", "HOM", "3PM", 3, "opportunity-rate-v3-pregame",
        "2026-12-05T16:31:00Z", payload={"role_metadata": {
            "is_role_flip": False, "historical_role": None,
            "pregame_expected_role": "starter",
        }},
    ))
    for market, value in (("PTS", 18), ("REB", 4), ("AST", 2), ("PRA", 24)):
        v2_rows.append(_forecast("nba1", "2", "Bench B", "HOM", market, value,
                                 f"opportunity-rate-v2:nba:{market}:test", "2026-12-05T15:00:00Z"))
    for market, value in (("PTS", 9), ("REB", 1), ("AST", 1), ("PRA", 11)):
        v2_rows.append(_forecast("nba1", "3", "Out C", "AWY", market, value,
                                 f"opportunity-rate-v2:nba:{market}:test", "2026-12-05T15:00:00Z"))
    nfl_rows = [
        _forecast("nfl1", pid, name, team, market, value,
                  f"opportunity-rate-v2:nfl:{market}:test", "2026-12-05T15:00:00Z",
                  sport="nfl", start="2026-12-05T23:00:00Z")
        for pid, name, team, market, value in [
            ("qb", "QB One", "HOM", "PASS_YDS", 245),
            ("qb", "QB One", "HOM", "RUSH_YDS", 110),
            ("ir", "IR QB", "HOM", "PASS_YDS", 320),
            ("backup", "Backup QB", "HOM", "PASS_YDS", 300),
            ("rb1", "Home RB One", "HOM", "RUSH_YDS", 72),
            ("rb2", "Home RB Two", "HOM", "RUSH_YDS", 25.01),
            ("rb2", "Home RB Two", "HOM", "REC_YDS", 14.35),
            ("out-rb", "Out RB", "HOM", "RUSH_YDS", 95),
            ("rb", "RB One", "AWY", "RUSH_YDS", 72),
            ("wr", "WR One", "HOM", "REC_YDS", 88),
            ("unknown", "Unknown Player", "HOM", "RUSH_YDS", 150),
        ]
    ]
    _write_archive(tmp_path, "forecasts/forecast_archive.sqlite.gz", forecast_schema,
                   {"forecast_snapshots": v2_rows + nfl_rows})
    if reverse_archive_order:
        v3_rows.reverse()
    _write_archive(tmp_path, "forecasts/opportunity_rate_v3_shadow.sqlite.gz", forecast_schema,
                   {"forecast_snapshots": v3_rows})
    lineup_schema = """
    CREATE TABLE snapshots (
        captured_at_utc TEXT, slate_date_et TEXT, espn_event_id TEXT, tipoff_utc TEXT,
        team_abbr TEXT, espn_athlete_id TEXT, player_name TEXT, injury_status TEXT,
        injury_detail TEXT, expected_role TEXT, role_confidence TEXT, source TEXT,
        is_pregame INTEGER, captured_at_bucket TEXT
    );
    """
    captured = "2026-12-05T16:00:00Z"
    lineup_rows = [
        (captured, "2026-12-05", "nba1", "2026-12-05T23:00:00Z", "HOM", "1",
         "Starter A", "QUESTIONABLE", "", "starter", "confirmed_pregame", "ESPN+NBA CDN", 1, captured),
        (captured, "2026-12-05", "nba1", "2026-12-05T23:00:00Z", "HOM", "2",
         "Bench B", "ACTIVE", "", "bench", "projected_depth_chart", "ESPN", 1, captured),
        (captured, "2026-12-05", "nba1", "2026-12-05T23:00:00Z", "AWY", "3",
         "Out C", "OUT", "", "starter", "projected_depth_chart", "ESPN", 1, captured),
    ]
    _write_archive(tmp_path, "forecasts/nba_pregame_lineups.sqlite.gz", lineup_schema,
                   {"snapshots": lineup_rows})
    game_schema = """
    CREATE TABLE game_forecasts (
        sport TEXT, event_id TEXT, home_team TEXT, away_team TEXT,
        scheduled_start_utc TEXT, fair_home_spread REAL, projected_total REAL,
        model_version TEXT, forecast_timestamp TEXT
    );
    """
    games = [
        _game("nba", "nba1", "HOM", "AWY", -4, 220, "2026-12-05T16:00:00Z"),
        _game("nfl", "nfl1", "HOM", "AWY", 3, 44.5, "2026-12-05T16:00:00Z"),
        _game("nfl", "future", "IND", "BUF", 0.39, 40, "2026-12-05T16:00:00Z",
              start="2026-12-06T18:00:00Z"),
    ]
    _write_archive(tmp_path, "forecasts/game_outcomes.sqlite.gz", game_schema,
                   {"game_forecasts": games})

    market_lines = {
        ("nba", "nba1"): {"sport": "nba", "event_id": "nba1", "home_team": "HOM", "away_team": "AWY",
                          "scheduled_start_utc": "2026-12-05T23:00:00Z",
                          "captured_at_utc": "2026-12-05T16:15:00Z",
                          "market_home_spread": -1.5, "market_total": 222.5, "provider": "DraftKings"},
        ("nfl", "nfl1"): {"sport": "nfl", "event_id": "nfl1", "home_team": "HOM", "away_team": "AWY",
                          "scheduled_start_utc": "2026-12-05T23:00:00Z",
                          "captured_at_utc": "2026-12-05T16:15:00Z",
                          "market_home_spread": None, "market_total": 42.0, "provider": "DraftKings"},
    }
    monkeypatch.setattr(exporter, "load_market_lines", lambda root: market_lines)
    result = export_reports(tmp_path, now=datetime(2026, 12, 5, 17, tzinfo=timezone.utc),
                            archive_nfl_weather=True)
    nba = result["nba"].read_text()
    nfl = result["nfl"].read_text()
    assert "opportunity-rate-v4 (no matching v4 pregame snapshots yet; v2 only)" in nba
    assert "| PRA (v2/v4) | PA (v2/v4) |" in nba
    assert "| 38/— | 32.0/— |" in nba
    assert "OUT exclusions: 1" in nba
    assert "| Starter A | HOM | STARTER, QUESTIONABLE, ROLE FLIP | 30 | 27/— |" in nba
    assert "Out C" not in nba
    assert "27/—" in nba
    assert "Starter A (bench→starter)" in nba
    assert "| Fair spread | Total | Mkt | Δ |" in nba
    assert "| HOM -4 | 220 | -1.5 / 222.5 | +2.5 / -2.5 |" in nba
    assert "NFL cheat sheet — 2026-12-05 ET" in nfl
    assert "| Fair spread | Total | Mkt | Δ |" in nfl
    assert "| HOM +3.0 | 40 | N/A / 42.0 | N/A / -2.0 |" in nfl
    assert "| BUF @ IND | IND +0.4 | 40 | N/A | N/A |" in nfl
    assert "## BUF @ IND" not in nfl
    assert "No v2 player projections available." not in nfl
    assert nfl.count("| QB One |") == 1
    assert "| QB One | HOM | QB | 245 | 110 |" in nfl
    assert "| Home RB One | HOM | RB1 |" in nfl
    assert "RUSH+REC" in nfl
    assert "| Home RB Two | HOM | RB2 | — | 25 | — | 14.3 | 39.4 |" in nfl
    assert "| Home RB Two | HOM | REC | — | 25 | — | 14.3 | 39.4 |" in nfl
    assert "| RB One | AWY | RB1 | — | 72 | — | — | 72.0 |" in nfl
    assert "| QB One | HOM | QB | 245 | 110 | — | — | — |" in nfl
    assert "| Weather |" in nfl and "⚠️ WIND 28mph / RAIN (-4.5)" in nfl
    assert "| RB One | AWY | RB1 |" in nfl
    assert "| WR One | HOM | REC (questionable) |" in nfl
    assert all(name not in nfl for name in ("IR QB", "Backup QB", "Out RB", "Unknown Player"))
    assert "not confirmed starters" in nfl

    snapshot = tmp_path / "forecasts" / "nfl_pregame_inactives.json"
    inactive = {
        "slate_date_et": "2026-12-05",
        "events": {"nfl1": {"HOM": ["qb", "ir", "rb2"]}},
    }
    snapshot.write_text(json.dumps(inactive))
    result = export_reports(tmp_path, now=datetime(2026, 12, 5, 17, tzinfo=timezone.utc), league="nfl")
    assert "nba" not in result and (tmp_path / "reports" / "today_nba.md").read_text() == nba
    scrubbed = result["nfl"].read_text()
    assert "OUT exclusions: 3" in scrubbed
    assert "AWY @ HOM ⚠️ BACKUP QB | HOM +3.0 | 40" in scrubbed
    assert "| Backup QB | HOM | QB |" in scrubbed
    assert "| QB One |" not in scrubbed and "| Home RB Two |" not in scrubbed

    market_lines[("nfl", "nfl1")]["market_home_spread"] = -6.5
    road_dog = export_reports(tmp_path, now=datetime(2026, 12, 5, 17, tzinfo=timezone.utc), league="nfl")
    assert "| RB One | AWY | RB1 ⚠️ SCRIPT |" in road_dog["nfl"].read_text()
    assert "| Home RB One | HOM | RB1 |" in road_dog["nfl"].read_text()
    market_lines[("nfl", "nfl1")]["market_home_spread"] = 7.5

    inactive["slate_date_et"] = "2026-12-04"
    snapshot.write_text(json.dumps(inactive))
    stale = export_reports(tmp_path, now=datetime(2026, 12, 5, 17, tzinfo=timezone.utc), league="nfl")
    assert "OUT exclusions: 0" in stale["nfl"].read_text()
    assert "Same-day NFL exclusion snapshot not available." in stale["nfl"].read_text()
    assert "| QB One | HOM | QB |" in stale["nfl"].read_text()
    assert "| Home RB Two | HOM | RB2 ⚠️ SCRIPT |" in stale["nfl"].read_text()
    assert "| Home RB Two | HOM | REC ⚠️ SCRIPT |" in stale["nfl"].read_text()
    assert "| WR One | HOM | REC (questionable) |" in stale["nfl"].read_text()

    def unavailable(request, *, timeout):
        raise URLError("ESPN unavailable")

    monkeypatch.setattr(exporter, "urlopen", unavailable)
    fallback = export_reports(tmp_path, now=datetime(2026, 12, 5, 17, tzinfo=timezone.utc))
    assert fallback["nba"].read_text() == nba
    fallback_nfl = fallback["nfl"].read_text()
    assert "| HOM +3.0 | 40 |" in fallback_nfl
    assert "No verified depth chart for AWY, HOM." in fallback_nfl
    assert "QB One" not in fallback_nfl and "Unknown Player" not in fallback_nfl


def test_removed_depth_chart_qb_still_flags_game_from_exclusion_position():
    game = {"event_id": "g", "home_team": "HOM", "away_team": "AWY"}
    players = {("HOM", "out"): {"PASS_YDS": 250}, ("HOM", "other"): {"PASS_YDS": 210}}
    depth = {"HOM": {"other": ("QB", 0, "")}}
    exclusions = {("g", "HOM"): {"out"}}
    assert exporter._backup_qb(game, players, depth, exclusions, {"g": {"HOM": {"out": "QB"}}})
    assert not exporter._backup_qb(game, players, depth, exclusions, {"g": {"HOM": {"out": "WR"}}})
    depth["HOM"]["out"] = ("QB", 1, "injured reserve")
    assert exporter._backup_qb(game, players, depth, {}, {}, same_day=True)
    assert not exporter._backup_qb(game, players, depth, {}, {})


def test_empty_archives_write_no_games_stubs(tmp_path):
    result = export_reports(tmp_path, now=datetime(2026, 12, 5, 17, tzinfo=timezone.utc))
    assert "No games scheduled." in result["nba"].read_text()
    assert "No games scheduled." in result["nfl"].read_text()

def test_nba_live_v3_header_pa_and_positive_spread(tmp_path, monkeypatch):
    game = {"event_id": "g", "home_team": "MIA", "away_team": "ATL",
            "fair_home_spread": 6, "projected_total": 220}
    def forecast(market, value, version, pid="1"):
        return {"event_id": "g", "player_id": pid, "player_name": f"Player {pid}",
                "team": "MIA", "market": market, "projected_value": value,
                "model_version": version, "projected_opportunity": 20,
                "payload_json": '{"role_metadata": {"role": "starter"}}'}

    live = [forecast("PTS", 20.2, exporter.MODEL_V3_PREGAME),
            forecast("AST", 4.1, exporter.MODEL_V3_PREGAME)]
    morning = [forecast("PTS", 10, exporter.MODEL_V3),
               forecast("AST", 2, exporter.MODEL_V3)]
    old = [forecast("PTS", 19, exporter.MODEL_V2)]
    monkeypatch.setattr(exporter, "_forecast_rows",
                        lambda root, name, *args, **kwargs: old if name == "forecast_archive.sqlite.gz" else morning + live)
    monkeypatch.setattr(exporter, "_game_rows", lambda *args: [game])
    monkeypatch.setattr(exporter, "_lineup_history", lambda *args: [{
        "espn_event_id": "g", "espn_athlete_id": "1", "team_abbr": "MIA",
        "slate_date_et": "2026-12-05", "is_pregame": 1, "source": "ESPN",
        "captured_at_utc": "2026-12-05T22:00:00Z",
        "tipoff_utc": "2026-12-05T23:00:00Z",
        "expected_role": "unknown", "injury_status": "QUESTIONABLE",
    }])
    now = datetime(2026, 12, 5, 23, tzinfo=timezone.utc)

    def render():
        return export_reports(tmp_path, now=now, league="nba")["nba"].read_text()

    report = render()
    assert "Player projections: opportunity-rate-v4 (no matching v4 pregame snapshots yet; v2 only)" in report
    assert "| ATL @ MIA | MIA +6.0 |" in report
    assert "| Player 1 | MIA | STARTER, QUESTIONABLE | 20 |" in report
    assert "| —/— | —/— |" in report
    live.clear()
    report = render()
    assert "Player projections: opportunity-rate-v4 (no matching v4 pregame snapshots yet; v2 only)" in report
    assert "| —/— | —/— |" in report


def test_partial_nba_capture_keeps_out_until_an_explicit_newer_update(tmp_path, monkeypatch):
    lineup_rows = []

    def lineup(stamp, team, pid, status):
        return {"espn_event_id": "g", "espn_athlete_id": pid, "team_abbr": team,
                "captured_at_utc": f"2026-12-05T{stamp}:00:00Z", "slate_date_et": "2026-12-05",
                "tipoff_utc": "2026-12-05T23:00:00Z", "is_pregame": 1, "source": "ESPN",
                "injury_status": status, "expected_role": "starter"}

    forecast = {"event_id": "g", "player_id": "b", "team": "AWY", "player_name": "Withheld Player",
                "market": "PTS", "projected_value": 20, "projected_opportunity": 31}
    lineup_rows.extend([lineup("17", "HOM", "a", "ACTIVE"), lineup("17", "AWY", "b", "OUT"),
                        lineup("18", "HOM", "a", "ACTIVE")])
    monkeypatch.setattr(exporter, "_rows", lambda path, table: lineup_rows if table == "snapshots" else [])
    monkeypatch.setattr(exporter, "_forecast_rows", lambda root, name, *args, **kwargs: (
        [forecast] if name == "forecast_archive.sqlite.gz" else []
    ))
    now = datetime(2026, 12, 5, 21, tzinfo=timezone.utc)

    def render():
        return export_reports(tmp_path, now=now, league="nba")["nba"].read_text()

    report = render()
    assert "OUT exclusions: 1" in report
    assert "Withheld Player" not in report
    lineup_rows.append(lineup("19", "AWY", "b", "UNKNOWN"))
    report = render()
    assert "OUT exclusions: 1" in report
    assert "Withheld Player" not in report
    lineup_rows.append(lineup("20", "AWY", "b", "ACTIVE"))
    report = render()
    assert "OUT exclusions: 0" in report
    assert "| Withheld Player | AWY | STARTER |" in report


def test_midday_base_reexport_preserves_saved_pregame_overlays(tmp_path, monkeypatch):
    from scripts.collect_espn_game_lines import merge_records

    base_at = "2026-12-05T15:00:00Z"
    lineup_at = "2026-12-05T16:00:00Z"
    pregame_at = "2026-12-05T16:30:00Z"
    start = "2026-12-05T23:00:00Z"
    forecast_schema = """
    CREATE TABLE forecast_snapshots (
        sport TEXT, event_id TEXT, event_start TEXT, player_id TEXT, player_name TEXT,
        team TEXT, market TEXT, projected_value REAL, projected_opportunity REAL,
        model_version TEXT, projection_at TEXT, archived_at TEXT, payload_json TEXT
    );
    """
    _write_archive(tmp_path, "forecasts/forecast_archive.sqlite.gz", forecast_schema,
                   {"forecast_snapshots": [
                       _forecast("nba1", "1", "Saved Starter", "HOM", "REB", 6, exporter.MODEL_V2, base_at),
                   ]})
    v3_rows = [
        _forecast("nba1", "1", "Saved Starter", "HOM", "REB", 8, exporter.MODEL_V3_PREGAME, pregame_at),
        _forecast("nba1", "2", "Saved OUT", "AWY", "PTS", 19, exporter.MODEL_V3, base_at),
    ]
    _write_archive(tmp_path, "forecasts/opportunity_rate_v3_shadow.sqlite.gz", forecast_schema,
                   {"forecast_snapshots": v3_rows})
    _write_archive(tmp_path, "forecasts/opportunity_rate_v4_shadow.sqlite.gz", forecast_schema,
                   {"forecast_snapshots": [
                       _forecast("nba1", "1", "Saved Starter", "HOM", "REB", 10, exporter.MODEL_V4,
                                 "2026-12-05T16:45:00Z",
                                 payload={"v3_projection_at": pregame_at, "lineup_captured_at": lineup_at}),
                   ]})
    _write_archive(tmp_path, "forecasts/nba_pregame_lineups.sqlite.gz", """
    CREATE TABLE snapshots (
        captured_at_utc TEXT, slate_date_et TEXT, espn_event_id TEXT, tipoff_utc TEXT,
        team_abbr TEXT, espn_athlete_id TEXT, player_name TEXT, injury_status TEXT,
        expected_role TEXT, source TEXT, is_pregame INTEGER
    );
    """, {"snapshots": [
        (lineup_at, "2026-12-05", "nba1", start, "HOM", "1", "Saved Starter", "ACTIVE", "starter", "ESPN", 1),
        (lineup_at, "2026-12-05", "nba1", start, "AWY", "2", "Saved OUT", "OUT", "starter", "ESPN", 1),
    ]})
    (tmp_path / "forecasts" / "nfl_pregame_inactives.json").write_text(json.dumps({
        "slate_date_et": "2026-12-05", "events": {"nfl1": {"HOM": ["out-qb"]}},
    }))
    game_schema = """
    CREATE TABLE game_forecasts (
        sport TEXT, event_id TEXT, home_team TEXT, away_team TEXT,
        scheduled_start_utc TEXT, fair_home_spread REAL, projected_total REAL,
        model_version TEXT, forecast_timestamp TEXT
    );
    """
    def write_base(when):
        _write_archive(tmp_path, "forecasts/game_outcomes.sqlite.gz", game_schema, {"game_forecasts": [
            _game("nba", "nba1", "HOM", "AWY", -4, 220, when),
            _game("nfl", "nfl1", "HOM", "AWY", 3, 44.5, when),
        ]})

    def mark(sport, event, captured, spread, total):
        return dict(sport=sport, event_id=event, home_team="HOM", away_team="AWY",
                    scheduled_start_utc=start, captured_at_utc=captured,
                    market_home_spread=spread, market_total=total, provider="ESPN test")

    nba_market = mark("nba", "nba1", lineup_at, -1.5, 222.5)
    nfl_market = mark("nfl", "nfl1", lineup_at, 2, 42.0)
    assert merge_records(tmp_path, [nba_market, nfl_market]) == 2
    write_base(base_at)
    first = export_reports(tmp_path, now=datetime(2026, 12, 5, 17, tzinfo=timezone.utc))
    assert "Saved Starter REB: v2 6 vs v4 10 (Δ +4.0)" in first["nba"].read_text()

    # A subsequent base workflow publishes a newer morning projection and game lines,
    # while the odds refresh is partial and supplies no quote for the NFL game.
    later = "2026-12-05T20:00:00Z"
    write_base(later)
    v3_rows.append(_forecast("nba1", "1", "Saved Starter", "HOM", "REB", 13, exporter.MODEL_V3, later))
    _write_archive(tmp_path, "forecasts/opportunity_rate_v3_shadow.sqlite.gz", forecast_schema,
                   {"forecast_snapshots": v3_rows})
    assert merge_records(tmp_path, [
        mark("nba", "nba1", later, None, 224.0),
        mark("nfl", "nfl1", later, None, None),
    ]) == 1
    second = export_reports(tmp_path, now=datetime(2026, 12, 5, 21, 42, tzinfo=timezone.utc))
    nba = second["nba"].read_text()
    assert "Generated: 2026-12-05 04:42 PM ET" in nba
    assert "Player projections: opportunity-rate-v4 (v2 comparison" in nba
    assert "OUT exclusions: 1" in nba and "Saved OUT" not in nba
    assert "Saved Starter REB: v2 6 vs v4 10 (Δ +4.0)" in nba
    assert "-1.5 / 224.0 | +2.5 / -4.0" in nba
    nfl = second["nfl"].read_text()
    assert "OUT exclusions: 1 (game feed)" in nfl
    assert "Same-day NFL exclusion snapshot not available." not in nfl
    assert "+2.0 / 42.0 | -1.0 / +2.5" in nfl



def test_nfl_script_thresholds_and_market_precedence():
    as_of = datetime(2026, 12, 5, 17, tzinfo=timezone.utc)
    game = {"sport": "nfl", "event_id": "nfl1", "home_team": "HOM", "away_team": "AWY",
            "scheduled_start_utc": "2026-12-05T23:00:00Z", "fair_home_spread": 8.0}
    market = {"sport": "nfl", "event_id": "nfl1", "home_team": "HOM", "away_team": "AWY",
              "scheduled_start_utc": game["scheduled_start_utc"],
              "captured_at_utc": "2026-12-05T16:15:00Z", "market_total": 42.0}
    for quote, expected in [(None, "HOM"), (-6.5, "AWY"), (-6.49, None),
                            (7.49, None), (7.5, "HOM"), (0, None)]:
        markets = {("nfl", "nfl1"): dict(market, market_home_spread=quote)}
        assert exporter._nfl_script_team(game, markets, as_of) == expected
    assert exporter._nfl_script_team(game, {}, as_of) == "HOM"


def test_nfl_rb_tags_use_depth_order_and_ignore_unknown_rank():
    eligible = {"backup": ("RB", 2, ""), "starter": ("RB", 0, ""),
                "unknown": ("RB", None, ""), "qb": ("QB", 0, "")}
    assert exporter._nfl_rb_tags(eligible) == {"starter": "RB1", "backup": "RB2"}


def test_lineup_only_publish_retains_exact_older_pair_but_withholds_stale_edges(tmp_path, monkeypatch):
    # Regression: a lineup-only commit wins, then the ESPN writer renders
    # before the matching v3/v4 publisher can push. An old pair survives, but
    # isn't silently reclassified as current.
    day = "2026-12-05"
    start = day + "T23:00:00Z"
    old, new = day + "T17:00:00Z", day + "T19:00:00Z"
    v3_at, v4_at = day + "T17:05:00Z", day + "T17:06:00Z"
    schema = """
    CREATE TABLE forecast_snapshots (
        sport TEXT, event_id TEXT, event_start TEXT, player_id TEXT, player_name TEXT,
        team TEXT, market TEXT, projected_value REAL, projected_opportunity REAL,
        model_version TEXT, projection_at TEXT, archived_at TEXT, payload_json TEXT
    );
    """
    lineups = []
    v2, v3, v4 = [], [], []
    def capture(event, pid, name, stamp, status="ACTIVE", role="starter"):
        lineups.append((stamp, day, event, start, "HOM", pid, name, status, role, "ESPN", 1))

    def pair(event, pid, name, cap, parent_at, child_at, value):
        v3.append(_forecast(event, pid, name, "HOM", "AST", value - 1,
                             exporter.MODEL_V3_PREGAME, parent_at,
                             payload={"lineup_captured_at": cap}))
        v4.append(_forecast(event, pid, name, "HOM", "AST", value,
                             exporter.MODEL_V4, child_at,
                             payload={"lineup_captured_at": cap, "v3_projection_at": parent_at}))

    for event, pid, name in [("g", "1", "Retained Starter"), ("g", "2", "Newly Out"),
                             ("h", "3", "Fresh Starter")]:
        v2.append(_forecast(event, pid, name, "HOM", "AST", 4, exporter.MODEL_V2, day + "T15:00:00Z"))
        capture(event, pid, name, old)
        pair(event, pid, name, old, v3_at, v4_at, 8)
    capture("g", "1", "Retained Starter", new)
    capture("g", "2", "Newly Out", new, "OUT", "out")
    capture("h", "3", "Fresh Starter", new)
    pair("h", "3", "Fresh Starter", new, day + "T19:05:00Z", day + "T19:06:00Z", 9)
    # Fresh v3 by itself must not discard the older exact v4 parent.
    v3.append(_forecast("g", "1", "Retained Starter", "HOM", "AST", 2,
                         exporter.MODEL_V3_PREGAME, day + "T19:05:00Z",
                         payload={"lineup_captured_at": new}))
    # A future capture cannot be treated as available for this render.
    # A timestamp-only update retains the edge but explicitly labels it stale.
    capture("h", "3", "Fresh Starter", day + "T19:30:00Z")
    capture("h", "3", "Fresh Starter", day + "T22:00:00Z", "OUT", "out")
    for name, rows in [("forecast_archive", v2), ("opportunity_rate_v3_shadow", v3),
                       ("opportunity_rate_v4_shadow", v4)]:
        _write_archive(tmp_path, "forecasts/" + name + ".sqlite.gz", schema,
                       {"forecast_snapshots": rows})
    _write_archive(tmp_path, "forecasts/nba_pregame_lineups.sqlite.gz", """
    CREATE TABLE snapshots (
        captured_at_utc TEXT, slate_date_et TEXT, espn_event_id TEXT, tipoff_utc TEXT,
        team_abbr TEXT, espn_athlete_id TEXT, player_name TEXT, injury_status TEXT,
        expected_role TEXT, source TEXT, is_pregame INTEGER
    );
    """, {"snapshots": lineups})
    games = [
        {"sport": "nba", "event_id": event, "away_team": away, "home_team": "HOM",
         "scheduled_start_utc": start, "fair_home_spread": -3, "projected_total": 220}
        for event, away in [("g", "AWY"), ("h", "AW2")]
    ]
    monkeypatch.setattr(exporter, "_game_rows", lambda *args: games)
    monkeypatch.setattr(exporter, "load_props", lambda root: [
        {"league": "nba", "event_id": event, "player_id": pid, "market": "AST",
         "line": 7.5 if event == "h" else 5.5, "book": "fanduel", "captured_at": new, "start_at": start}
        for event, pid in [("g", "1"), ("g", "2"), ("h", "3")]
    ])
    now = datetime(2026, 12, 5, 20, tzinfo=timezone.utc)
    report = export_reports(tmp_path, now=now, league="nba")["nba"].read_text()
    edges = report.split("## Top Edges")[1].split("## AWY")[0]
    assert "Retained Starter" not in edges
    assert "| Fresh Starter | HOM | AST | Over | 7.5 (FD) | 1.2× | +1.5 | v4 STALE, ⚠️ OVER (45% bucket) |" in edges
    assert "Newly Out" not in report
    assert "OUT exclusions: 1" in report
    assert "v4 STALE: retained pregame projection(s) from 12:06 PM ET" in report
    assert "| Retained Starter | HOM | STARTER, v4 STALE | — | —/— | —/— | 4/8 |" in report
    assert "| Fresh Starter | HOM | STARTER, v4 STALE | — | —/— | —/— | 4/9 |" in report
    # Same-day new exact pair clears stale behavior; next-day report never
    # reuses either older snapshot.
    pair("g", "1", "Retained Starter", new, day + "T19:07:00Z", day + "T19:08:00Z", 7)
    pair("h", "3", "Fresh Starter", day + "T19:30:00Z", day + "T19:35:00Z", day + "T19:36:00Z", 9)
    for name, rows in [("opportunity_rate_v3_shadow", v3), ("opportunity_rate_v4_shadow", v4)]:
        _write_archive(tmp_path, "forecasts/" + name + ".sqlite.gz", schema,
                       {"forecast_snapshots": rows})
    report = export_reports(tmp_path, now=now, league="nba")["nba"].read_text()
    assert "v4 STALE" not in report and "Retained Starter" in report.split("## Top Edges")[1].split("## AWY")[0]
    tomorrow = export_reports(tmp_path, now=datetime(2026, 12, 6, 20, tzinfo=timezone.utc), league="nba")["nba"].read_text()
    assert "Retained Starter" not in tomorrow


def test_nfl_depth_slots_keep_questionable_wr_until_explicit_out(tmp_path, monkeypatch):
    day = "2026-12-21"
    start = "2026-12-22T01:15:00Z"
    now = datetime(2026, 12, 21, 23, tzinfo=timezone.utc)
    game = dict(sport="nfl", event_id="mnf", away_team="KC", home_team="NE",
                scheduled_start_utc=start, fair_home_spread=10, projected_total=37)
    rows = [
        dict(event_id="mnf", player_id=pid, player_name=name, team="NE", market="REC_YDS",
             projected_value=yards, model_version=exporter.MODEL_V2, event_start=start)
        for pid, name, yards in [
            ("1", "Hollins", 44), ("2", "Henry", 43), ("3", "Doubs", 43),
            ("4", "DeMario Douglas", 36), ("5", "Fourth Wideout", 30), ("6", "Second TE", 15),
        ]
    ]
    chart = {"1": ("WR", 0, ""), "2": ("TE", 0, ""), "3": ("WR", 0, ""),
             "4": ("WR", 0, "questionable"), "5": ("WR", 1, ""), "6": ("TE", 1, "")}
    monkeypatch.setattr(exporter, "_game_rows", lambda *args, **kwargs: [game])
    monkeypatch.setattr(exporter, "_forecast_rows", lambda *args, **kwargs: rows)
    monkeypatch.setattr(exporter, "_nfl_depth_chart", lambda team: chart if team == "NE" else {})
    def render():
        return export_reports(tmp_path, now=now, league="nfl")["nfl"].read_text()
    report = render()
    assert "| DeMario Douglas | NE | REC (questionable) |" in report
    assert "| Fourth Wideout | NE | REC |" in report
    assert "| Second TE | NE | REC |" in report
    chart["4"] = ("WR", 0, "")
    assert "| DeMario Douglas | NE | REC |" in render()
    # A confirmed game inactive excludes him even if the depth feed says active.
    path = tmp_path / "forecasts" / "nfl_pregame_inactives.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"slate_date_et": day, "events": {"mnf": {"NE": ["4"]}}}))
    assert "DeMario Douglas" not in render()


def test_nfl_report_does_not_mix_old_receiver_rows_and_holds_edges_on_qb_change(tmp_path, monkeypatch):
    start = "2026-12-22T01:15:00Z"
    old, stamp = "2026-12-21T17:00:00Z", "2026-12-21T23:00:00Z"
    now = datetime(2026, 12, 21, 23, 30, tzinfo=timezone.utc)
    game = dict(sport="nfl", event_id="mnf", away_team="KC", home_team="NE",
                scheduled_start_utc=start, fair_home_spread=10, projected_total=37)
    def row(pid, name, market, value, revision=None):
        return dict(event_id="mnf", player_id=pid, player_name=name, team="NE", market=market,
                    projected_value=value, model_version=exporter.MODEL_V2, event_start=start,
                    projection_at=revision or old,
                    payload_json=json.dumps({"nfl_team_revision": revision,
                        "nfl_active_qb_id": "1", "nfl_qb_projection_available": True} if revision else {}))
    rows = [row("1", "Primary QB", "PASS_YDS", 220),
            row("2", "Backup QB", "PASS_YDS", 130, stamp),
            row("3", "Receiver", "REC_YDS", 40, stamp),
            row("4", "Obsolete Receiver", "REC_YDS", 80)]
    chart = {"1": ("QB", 0, "out"), "2": ("QB", 1, "questionable"),
             "3": ("WR", 0, "questionable"), "4": ("WR", 1, "")}
    monkeypatch.setattr(exporter, "_game_rows", lambda *args, **kwargs: [game])
    monkeypatch.setattr(exporter, "_forecast_rows", lambda *args, **kwargs: rows)
    monkeypatch.setattr(exporter, "_nfl_depth_chart", lambda team: chart if team == "NE" else {})
    monkeypatch.setattr(exporter, "load_props", lambda *args: [{
        "league": "nfl", "event_id": "mnf", "player_id": "3", "market": "REC_YDS",
        "line": 30.5, "book": "fanduel", "captured_at": old, "start_at": start,
    }])
    report = export_reports(tmp_path, now=now, league="nfl")["nfl"].read_text()
    assert "⚠️ BACKUP QB" in report
    assert "Obsolete Receiver" not in report
    assert "Receiving/combined Top Edges withheld pending verified QB refresh: NE" in report
    assert "| Receiver | NE | REC (questionable) |" in report
    assert "| Receiver | NE | REC_YDS |" not in report
    for r in rows:
        meta = json.loads(r["payload_json"])
        if meta:
            meta["nfl_active_qb_id"] = "2"
            r["payload_json"] = json.dumps(meta)
    report = export_reports(tmp_path, now=now, league="nfl")["nfl"].read_text()
    assert "pending verified QB refresh" not in report
    assert "| Receiver | NE | REC_YDS | Over |" in report
    assert "QUESTIONABLE" in report


def test_star_out_guardrail_uses_exact_event_team_and_baseline_in_render(tmp_path, monkeypatch):
    day = "2026-12-05"
    start = day + "T23:00:00Z"
    now = datetime(2026, 12, 5, 20, tzinfo=timezone.utc)
    stamp = day + "T17:00:00Z"
    game = dict(sport="nba", event_id="g", home_team="HOM", away_team="AWY",
                scheduled_start_utc=start, forecast_timestamp=stamp, fair_home_spread=-2, projected_total=220)
    def row(pid, name, team, market, value, minutes=24):
        return dict(event_id="g", player_id=pid, player_name=name, team=team, market=market,
                    projected_value=value, projected_opportunity=minutes, model_version=exporter.MODEL_V2,
                    event_start=start, projection_at=stamp, archived_at=stamp)
    rows = [row("1", "Out Star", "HOM", "PRA", 20), row("2", "Active Teammate", "HOM", "AST", 3),
            row("3", "Opponent", "AWY", "AST", 3)]
    lineups = [dict(espn_event_id="g", espn_athlete_id="1", team_abbr="HOM",
                    slate_date_et=day, tipoff_utc=start, captured_at_utc=stamp,
                    injury_status="OUT", expected_role="out", source="ESPN", is_pregame=1)]
    monkeypatch.setattr(exporter, "_game_rows", lambda *args, **kwargs: [game])
    monkeypatch.setattr(exporter, "_forecast_rows", lambda root, archive, *args, **kwargs:
                        rows if archive == "forecast_archive.sqlite.gz" else [])
    monkeypatch.setattr(exporter, "_lineup_history", lambda *args: lineups)
    monkeypatch.setattr(exporter, "_nba_matched_v4", lambda *args:
                        ({("g", "2", "AST"): 3, ("g", "3", "AST"): 3}, {}, {}, False))
    monkeypatch.setattr(exporter, "load_props", lambda *args: [
        dict(league="nba", event_id="g", player_id=pid, market="AST", line=5,
             book="fanduel", captured_at=stamp, start_at=start)
        for pid in ("2", "3")
    ])
    def render():
        report = export_reports(tmp_path, now=now, league="nba")["nba"].read_text()
        return report.split("## Top Edges")[1].split("## AWY @ HOM")[0]
    section = render()
    assert "| Active Teammate | HOM | AST | Under |" not in section
    assert "| Active Teammate | HOM | AST | 3.0 | 5 (FD) | -2.0 | ⚠️ STAR OUT — usage spike risk |" in section
    assert "| Opponent | AWY | AST | Under |" in section

    # Threshold is inclusive for PRA; an exactly 28 minute baseline also blocks.
    rows[0]["projected_value"] = 19.9
    assert "| Active Teammate | HOM | AST | Under |" in render()
    rows[0]["projected_opportunity"] = 28
    assert "| Active Teammate | HOM | AST | Under |" not in render()
    # A newly active player or a prior/future game cannot block the current team.
    lineups[0]["espn_event_id"] = "other"
    assert "| Active Teammate | HOM | AST | Under |" in render()
    lineups[0]["espn_event_id"] = "g"
    lineups.append(dict(lineups[0], captured_at_utc=day + "T19:00:00Z", injury_status="ACTIVE"))
    assert "| Active Teammate | HOM | AST | Under |" in render()


def test_nfl_rb1_out_blocker_uses_unfiltered_depth_before_promotion(tmp_path, monkeypatch):
    start = "2026-12-22T01:15:00Z"
    stamp = "2026-12-21T17:00:00Z"
    now = datetime(2026, 12, 21, 23, tzinfo=timezone.utc)
    game = dict(sport="nfl", event_id="mnf", away_team="KC", home_team="NE",
                scheduled_start_utc=start, fair_home_spread=3, projected_total=42)
    chart = {"starter": ("RB", 0, ""), "backup": ("RB", 1, ""), "wr": ("WR", 0, "")}
    rows = [dict(event_id="mnf", player_id=pid, player_name=name, team="NE", market=market,
                 projected_value=value, event_start=start)
            for pid, name, market, value in [
                ("backup", "Backup RB", "RUSH_YDS", 35), ("wr", "Active WR", "REC_YDS", 35)
            ]]
    monkeypatch.setattr(exporter, "_game_rows", lambda *args, **kwargs: [game])
    monkeypatch.setattr(exporter, "_forecast_rows", lambda *args, **kwargs: rows)
    monkeypatch.setattr(exporter, "_nfl_depth_chart", lambda team: chart if team == "NE" else {})
    monkeypatch.setattr(exporter, "load_props", lambda *args: [
        dict(league="nfl", event_id="mnf", player_id=pid, market=market, line=44,
             book="fanduel", captured_at=stamp, start_at=start)
        for pid, market in [("backup", "RUSH_YDS"), ("wr", "REC_YDS")]
    ])
    def render():
        return export_reports(tmp_path, now=now, league="nfl")["nfl"].read_text()
    assert "| Backup RB | NE | RUSH_YDS | Under |" in render()
    path = tmp_path / "forecasts" / "nfl_pregame_inactives.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"slate_date_et": "2026-12-21", "events": {"mnf": {"NE": ["starter"]}}}))
    report = render()
    assert "| Backup RB | NE | RUSH_YDS | Under |" not in report
    assert "| Backup RB | NE | RUSH_YDS | 35.0 | 44 (FD) | -9.0 | ⚠️ RB1 OUT — workload spike risk |" in report
    assert "| Active WR | NE | REC_YDS | Under |" in report
    assert "| Backup RB | NE | RB1 |" in report


def test_nba_game_line_edges_exclude_check_news_missing_and_started():
    from scripts.nba_context import context_from_rows
    now = datetime(2026, 12, 5, 20, tzinfo=timezone.utc)
    stamp = "2026-12-05T17:00:00Z"
    def game(event, start="2026-12-05T23:00:00Z", **kw):
        return dict(sport="nba", event_id=event, home_team="HOM", away_team="AWY",
                    scheduled_start_utc=start, forecast_timestamp=stamp,
                    fair_home_spread=-4, projected_total=222, **kw)
    fair = [game("home"), game("away"), game("check_news"), game("missing"),
            game("started", "2026-12-05T19:00:00Z"), game("future")]
    fair[5]["forecast_timestamp"] = "2026-12-05T21:00:00Z"
    markets = {("nba", row["event_id"]): dict(row, captured_at_utc=stamp,
                market_home_spread=spread, market_total=total)
               for row, spread, total in zip(fair, [-2, -6, 1, None, -2, -2],
                                             [220, 225, 218, None, 220, 220])}
    context = context_from_rows(fair, markets, [], now.date(), now)
    lines = []
    exporter._nba_game_line_edges(lines, fair, markets, context, now)
    text = "\n".join(lines)
    assert "| AWY @ HOM | ATS | HOM -2.0 | +2.0 |" in text
    assert "| AWY @ HOM | ATS | AWY +6.0 | -2.0 |" in text
    assert "| AWY @ HOM | O/U | Over 220.0 | +2.0 |" in text
    assert "| AWY @ HOM | O/U | Under 225.0 | -3.0 |" in text
    assert len([line for line in lines if line.startswith("| AWY @ HOM")]) == 4


def test_star_out_falls_back_to_prior_appearance_pra_when_no_forecast(tmp_path):
    day = datetime(2026, 12, 5, 20, tzinfo=timezone.utc)
    path = tmp_path / "data" / "nba" / "games.json"
    path.parent.mkdir(parents=True)
    def box(hours, pra, dnp=False):
        return {"date_utc": f"2026-12-{hours:02}T01:00:00Z", "players": [
            {"athlete_id": "1", "stats": {"minutes": "25:00", "points": pra - 5,
                                         "rebounds": 3, "assists": 2}, "dnp": dnp}]}
    # The DNP and same-ET-day box cannot inflate the five-game average.
    path.write_text(json.dumps({"games": {"prior": box(4, 21),
        "dnp": box(5, 100, True), "future": box(6, 100)}}))
    minutes, pra = exporter._read_nba_player_baselines(tmp_path, day.date())
    assert minutes == {"1": 25.0} and pra == {"1": 21.0}
    start = "2026-12-05T23:00:00Z"
    events = {"g": dict(scheduled_start_utc=start, home_team="HOM", away_team="AWY")}
    lineups = {("g", "1"): dict(injury_status="OUT", team_abbr="HOM", tipoff_utc=start)}
    assert exporter._nba_star_out_teams(lineups, events, {}, {}, minutes, pra, day) == {("g", "HOM")}
    lineups[("g", "1")]["tipoff_utc"] = "2026-12-05T23:30:00Z"
    assert not exporter._nba_star_out_teams(lineups, events, {}, {}, minutes, pra, day)
