import gzip
import io
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError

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


def test_daily_markdown_uses_pregame_v3_excludes_out_and_lists_nfl(tmp_path, monkeypatch):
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
            ("rb2", "Home RB Two", "HOM", "RUSH_YDS", 25),
            ("rb2", "Home RB Two", "HOM", "REC_YDS", 14),
            ("out-rb", "Out RB", "HOM", "RUSH_YDS", 95),
            ("rb", "RB One", "AWY", "RUSH_YDS", 72),
            ("wr", "WR One", "HOM", "REC_YDS", 88),
            ("unknown", "Unknown Player", "HOM", "RUSH_YDS", 150),
        ]
    ]
    _write_archive(tmp_path, "forecasts/forecast_archive.sqlite.gz", forecast_schema,
                   {"forecast_snapshots": v2_rows + nfl_rows})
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
         "Starter A", "QUESTIONABLE", "", "starter", "confirmed_pregame", "ESPN", 1, captured),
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
    ]
    _write_archive(tmp_path, "forecasts/game_outcomes.sqlite.gz", game_schema,
                   {"game_forecasts": games})

    result = export_reports(tmp_path, now=datetime(2026, 12, 5, 17, tzinfo=timezone.utc))
    nba = result["nba"].read_text()
    nfl = result["nfl"].read_text()
    assert "opportunity-rate-v3-pregame" in nba
    assert "OUT exclusions: 1" in nba
    assert "Starter A" in nba and "QUESTIONABLE" in nba and "ROLE FLIP" in nba
    assert "Out C" not in nba
    assert "27/31" in nba
    assert "Starter A (bench→starter)" in nba
    assert "HOM -4" in nba and "220" in nba
    assert "NFL cheat sheet — 2026-12-05 ET" in nfl
    assert "HOM 3" in nfl and "44.5" in nfl
    assert nfl.count("| QB One |") == 1
    assert "| QB One | HOM | QB | 245 | 110 |" in nfl
    assert "| Home RB One | HOM | RB |" in nfl
    assert "| Home RB Two | HOM | RB |" in nfl
    assert "| Home RB Two | HOM | REC |" in nfl
    assert "| RB One | AWY | RB |" in nfl
    assert "| WR One | HOM | REC (questionable) |" in nfl
    assert all(name not in nfl for name in ("IR QB", "Backup QB", "Out RB", "Unknown Player"))
    assert "not confirmed starters" in nfl

    def unavailable(request, *, timeout):
        raise URLError("ESPN unavailable")

    monkeypatch.setattr(exporter, "urlopen", unavailable)
    fallback = export_reports(tmp_path, now=datetime(2026, 12, 5, 17, tzinfo=timezone.utc))
    assert fallback["nba"].read_text() == nba
    fallback_nfl = fallback["nfl"].read_text()
    assert "HOM 3" in fallback_nfl and "44.5" in fallback_nfl
    assert "No verified depth chart for AWY, HOM." in fallback_nfl
    assert "QB One" not in fallback_nfl and "Unknown Player" not in fallback_nfl


def test_empty_archives_write_no_games_stubs(tmp_path):
    result = export_reports(tmp_path, now=datetime(2026, 12, 5, 17, tzinfo=timezone.utc))
    assert "No games scheduled." in result["nba"].read_text()
    assert "No games scheduled." in result["nfl"].read_text()
