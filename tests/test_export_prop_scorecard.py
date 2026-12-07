import gzip
import json
import shutil
import sqlite3
from datetime import date, datetime, timedelta, timezone

from scripts.export_prop_scorecard import export_scorecard

UTC = timezone.utc
NOW = datetime(2026, 12, 6, 17, tzinfo=UTC)
GAME = datetime(2026, 12, 5, 23, tzinfo=UTC)
V2 = "opportunity-rate-v2"
V3 = "opportunity-rate-v3-pregame"
V4 = "opportunity-rate-v4"


def _snapshot(sid, *, sport="nba", market="PTS", version=V2, event="game", player="p",
              start=GAME, projection=None, projected=10, book=None, line=None, input_at=None):
    projection = projection or start - timedelta(hours=2)
    return (
        sid, sport, event, start.isoformat(), player, "HOM", market, version,
        projected, projection.isoformat(), (input_at or start - timedelta(hours=3)).isoformat(),
        projection.isoformat(), json.dumps({"book": book, "line": line}),
    )


def _result(sid, actual, *, result_id=None, result_status="final", newer=None,
            retrieved=GAME + timedelta(hours=3)):
    return (result_id or sid, sid, actual, "graded" if result_status == "final" else "void",
            result_status, retrieved.isoformat(), retrieved.isoformat(), newer)


def _archive(tmp_path, name, snapshots, results):
    root = tmp_path / "forecasts"
    root.mkdir(exist_ok=True)
    sqlite_path = root / name.removesuffix(".gz")
    with sqlite3.connect(sqlite_path) as connection:
        connection.executescript("""
            CREATE TABLE forecast_snapshots (
                snapshot_id TEXT PRIMARY KEY,sport TEXT,event_id TEXT,event_start TEXT,
                player_id TEXT,team TEXT,market TEXT,model_version TEXT,projected_value REAL,
                projection_at TEXT,projection_input_at TEXT,archived_at TEXT,payload_json TEXT
            );
            CREATE TABLE forecast_results (
                result_id TEXT PRIMARY KEY,snapshot_id TEXT,actual_stat REAL,
                settlement TEXT,game_status TEXT,retrieved_at TEXT,attached_at TEXT,
                supersedes_result_id TEXT
            );
        """)
        connection.executemany("INSERT INTO forecast_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", snapshots)
        connection.executemany("INSERT INTO forecast_results VALUES (?,?,?,?,?,?,?,?)", results)
    with sqlite_path.open("rb") as source, gzip.open(root / name, "wb") as target:
        shutil.copyfileobj(source, target)
    sqlite_path.unlink()


def test_scorecard_deduplicates_latest_and_uses_only_real_lines(tmp_path):
    boundary = datetime(2026, 11, 23, 5, tzinfo=UTC)
    _archive(tmp_path, "forecast_archive.sqlite.gz", [
        _snapshot("older", projected=30, version=V2 + ":older"),
        _snapshot("latest", projection=GAME - timedelta(hours=1), book="fd", line=8),
        _snapshot("wrong_side", player="q", projected=12, book="fd", line=10),
        _snapshot("actual_push", player="push", projected=7, book="fd", line=10),
        _snapshot("point_on_line", player="line", projected=9, book="fd", line=9),
        _snapshot("no_book", player="unpriced", projected=11, line=8),
        _snapshot("boundary", event="early", start=boundary, projected=4),
        _snapshot("too_old", start=boundary - timedelta(seconds=1), event="old"),
        _snapshot("after_tip", projection=GAME + timedelta(seconds=1), player="late"),
        _snapshot("no_grade", player="pending"),
        _snapshot("void", player="dnp"),
    ], [
        _result("older", 1), _result("latest", 2), _result("latest", 12, result_id="corrected", newer="latest"),
        _result("latest", 99, result_id="future_correction", newer="corrected", retrieved=NOW + timedelta(hours=1)),
        _result("wrong_side", 9), _result("actual_push", 10), _result("point_on_line", 17),
        _result("no_book", 10), _result("boundary", 7), _result("too_old", 100),
        _result("after_tip", 100), _result("void", None, result_status="void"),
    ])
    path = export_scorecard(tmp_path, now=NOW)
    report = path.read_text()
    assert path == tmp_path / "reports" / "scorecard.md"
    assert "Nov 23, 2026 to Dec 06, 2026 ET" in report
    assert "| PTS | v2 | 6 | 3.33 | +2.00 | 50% (2) |" in report
    assert "| PTS | v3-pregame | 0 | — | — | N/A (0) |" in report


def test_shadow_model_grouping_and_empty_archive(tmp_path):
    _archive(tmp_path, "opportunity_rate_v3_shadow.sqlite.gz", [
        _snapshot("morning", market="AST", version="opportunity-rate-v3"),
        _snapshot("pregame", market="AST", version=V3, projected=6),
    ], [_result("morning", 99), _result("pregame", 4)])
    _archive(tmp_path, "opportunity_rate_v4_shadow.sqlite.gz", [
        _snapshot("v4", market="AST", version=V4, projected=5),
    ], [_result("v4", 4)])
    report = export_scorecard(tmp_path, now=NOW, report_day=date(2026, 12, 6)).read_text()
    assert "| AST | v2 | 0 | — | — | N/A (0) |" in report
    assert "| AST | v3-pregame | 1 | 2.00 | -2.00 | N/A (0) |" in report
    assert "| AST | v4 shadow | 1 | 1.00 | -1.00 | N/A (0) |" in report


def test_nfl_combo_requires_both_graded_legs_from_same_forecast(tmp_path):
    def legs(player, *, offset=timedelta(milliseconds=500), changed_input=False):
        projection = GAME - timedelta(hours=2)
        return [
            _snapshot(player + "rush", player=player, sport="nfl", market="RUSH_YDS", projected=40),
            _snapshot(player + "rec", player=player, sport="nfl", market="REC_YDS", projected=16,
                      projection=projection + offset,
                      input_at=GAME - timedelta(hours=4 if changed_input else 3)),
        ]

    _archive(tmp_path, "forecast_archive.sqlite.gz",
        legs("pair") + legs("mismatch", changed_input=True) + legs("late", offset=timedelta(hours=1))
        + legs("partial"),
        [_result(player + "rush", 50) for player in ("pair", "mismatch", "late", "partial")]
        + [_result(player + "rec", 0) for player in ("pair", "mismatch", "late")],
    )
    report = export_scorecard(tmp_path, now=NOW).read_text()
    assert "| RUSH+REC | 1 | 6.00 | -6.00 | N/A (0) |" in report
    assert "| RUSH_YDS | 4 | 10.00 | +10.00 | N/A (0) |" in report
    assert "| REC_YDS | 3 | 16.00 | -16.00 | N/A (0) |" in report
