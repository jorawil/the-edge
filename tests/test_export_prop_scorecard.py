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
              start=GAME, projection=None, projected=10, book=None, line=None, input_at=None,
              capture=None, parent=None):
    projection = projection or start - timedelta(hours=2)
    return (
        sid, sport, event, start.isoformat(), player, "HOM", market, version,
        projected, projection.isoformat(), (input_at or start - timedelta(hours=3)).isoformat(),
        projection.isoformat(), json.dumps({
            "book": book, "line": line, "lineup_captured_at": capture, "v3_snapshot_id": parent,
        }),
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
    assert "| AST | v4 | 1 | 1.00 | -1.00 | N/A (0) |" in report


def test_nba_pa_uses_coherent_revisions_and_matched_table_uses_exact_v3_parent(tmp_path):
    first_capture = (GAME - timedelta(hours=3)).isoformat()
    latest_capture = (GAME - timedelta(hours=2)).isoformat()
    v4_time = GAME - timedelta(hours=1, minutes=30)
    _archive(tmp_path, "forecast_archive.sqlite.gz", [
        _snapshot("v2_pts", projected=15, book="Book A", line=16),
        _snapshot("v2_ast", market="AST", projected=8, book="Book A", line=5),
        _snapshot("mixed_pts", player="mixed", projected=90),
        _snapshot("mixed_ast", player="mixed", market="AST",
                  input_at=GAME - timedelta(hours=4)),
    ], [_result("v2_pts", 20), _result("v2_ast", 7), _result("mixed_pts", 1), _result("mixed_ast", 1)])

    _archive(tmp_path, "opportunity_rate_v3_shadow.sqlite.gz", [
        _snapshot("parent_pts", version=V3, projected=18, capture=first_capture),
        _snapshot("parent_ast", version=V3, market="AST", projected=10, capture=first_capture),
        _snapshot("latest_pts", version=V3, projected=30, capture=latest_capture,
                  projection=GAME - timedelta(hours=1)),
        _snapshot("latest_ast", version=V3, market="AST", projected=3, capture=latest_capture,
                  projection=GAME - timedelta(hours=1)),
        _snapshot("other_player", version=V3, player="other", projected=35),
        _snapshot("reb_disagree", version=V3, market="REB", projected=4),
    ], [
        _result("parent_pts", 20), _result("parent_ast", 7),
        _result("latest_pts", 20), _result("latest_ast", 7), _result("other_player", 20),
        _result("reb_disagree", 7),
    ])

    _archive(tmp_path, "opportunity_rate_v4_shadow.sqlite.gz", [
        _snapshot("child_pts", version=V4, parent="parent_pts", projected=22, capture=first_capture,
                  projection=v4_time),
        _snapshot("child_ast", version=V4, parent="parent_ast", market="AST", projected=5,
                  capture=first_capture, projection=v4_time),
        _snapshot("broken_parent", version=V4, parent="other_player", projected=99,
                  projection=GAME - timedelta(hours=1)),
        _snapshot("wrong_event", version=V4, parent="parent_pts", event="other_game", projected=88),
        _snapshot("child_disagree", version=V4, parent="reb_disagree", market="REB", projected=5,
                  projection=v4_time),
        _snapshot("missing_parent", version=V4, market="PRA", projected=30),
    ], [
        _result("child_pts", 20), _result("child_ast", 7), _result("broken_parent", 20),
        _result("wrong_event", 20), _result("child_disagree", 8), _result("missing_parent", 27),
    ])

    report = export_scorecard(tmp_path, now=NOW).read_text()
    assert "| PA | v2 | 1 | 4.00 | +4.00 | N/A (0) |" in report
    assert "| PA | v3-pregame | 1 | 6.00 | -6.00 | N/A (0) |" in report
    assert "| PA | v4 | 1 | 0.00 | +0.00 | N/A (0) |" in report
    assert "Δ = v4 MAE − v3 MAE" in report
    assert "NBA matched · v3-pregame vs v4" in report
    assert "v4 includes prior shadow runs" in report
    assert "| PA | 1 | 1.00 | 0.00 | -1.00 | -1.00 | +0.00 |" in report
    assert "| PTS | 1 | 2.00 | 2.00 | +0.00 | +2.00 | -2.00 |" in report
    assert "| AST | 1 | 3.00 | 2.00 | -1.00 | -3.00 | +2.00 |" in report
    assert "| REB | 0 | — | — | — | — | — |" in report
    assert "| PRA | 0 | — | — | — | — | — |" in report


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


def test_game_lines_latest_pregame_push_safe_and_keeps_prop_grades(tmp_path, monkeypatch):
    from scripts import export_prop_scorecard as exporter

    root = tmp_path / "forecasts"
    root.mkdir()
    db = root / "game_outcomes.sqlite"
    pre = GAME - timedelta(hours=2)
    full = GAME + timedelta(hours=3)
    # market ATS = home -3, O/U = 220. +2 ATS edge is a home pick.
    cases = [
        ("win", "nba", -5, 223, 6, 222, "final"),
        ("loss", "nba", -2, 221, 8, 213, "final"),  # away +3 doesn't cover
        ("push", "nba", -5, 218, 3, 220, "final"),
        ("noedge", "nba", -3, 220, 3, 220, "final"),
        ("nonfinal", "nba", -5, 223, None, None, "suspended"),
        ("noodds", "nba", -5, 223, 6, 222, "final"),
        ("lateodds", "nba", -5, 223, 6, 222, "final"),
        ("swapped", "nba", -5, 223, 6, 222, "final"),
        ("partial", "nfl", -5, 42, 7, 47, "final"),
        ("totalunder", "nfl", -1, 42, 6, 42, "final"),
    ]
    market = {}
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE game_forecasts (
                forecast_id TEXT, sport TEXT, event_id TEXT, home_team TEXT, away_team TEXT,
                scheduled_start_utc TEXT, fair_home_spread REAL, projected_total REAL,
                forecast_timestamp TEXT, input_cutoff_timestamp TEXT, model_version TEXT);
            CREATE TABLE game_results (
                result_id TEXT, sport TEXT, event_id TEXT, retrieved_at TEXT, actual_margin REAL,
                actual_total REAL, status TEXT, supersedes_result_id TEXT);
        """)
        for event, sport, fair, projected, margin, actual, status in cases:
            identity = (sport, event, "HOM", "AWY", GAME.isoformat())
            conn.execute("INSERT INTO game_forecasts VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (event, *identity, fair, projected, pre.isoformat(), pre.isoformat(),
                          "game-outcomes-v1"))
            conn.execute("INSERT INTO game_results VALUES (?,?,?,?,?,?,?,?)",
                         (event, sport, event, full.isoformat(), margin, actual, status, None))
            market[(sport, event)] = {
                "sport": sport, "event_id": event, "home_team": "HOM", "away_team": "AWY",
                "scheduled_start_utc": GAME.isoformat(), "captured_at_utc": pre.isoformat(),
                "market_home_spread": -3, "market_total": 220 if sport == "nba" else 44,
            }
        conn.execute("INSERT INTO game_forecasts VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            "older", "nba", "win", "HOM", "AWY", GAME.isoformat(), 0, 218,
            (pre - timedelta(hours=1)).isoformat(), (pre - timedelta(hours=1)).isoformat(), "game-outcomes-v1",
        ))
        conn.execute("INSERT INTO game_forecasts VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            "late", "nba", "win", "HOM", "AWY", GAME.isoformat(), 0, 218,
            GAME.isoformat(), pre.isoformat(), "game-outcomes-v1",
        ))
        conn.execute("INSERT INTO game_results VALUES (?,?,?,?,?,?,?,?)", (
            "corrected", "nba", "loss", (full + timedelta(hours=1)).isoformat(), 2, 213, "final", "loss",
        ))
        conn.execute("INSERT INTO game_results VALUES (?,?,?,?,?,?,?,?)", (
            "future", "nba", "loss", (NOW + timedelta(hours=1)).isoformat(), 40, 350, "final", "corrected",
        ))
    with db.open("rb") as src, gzip.open(str(db) + ".gz", "wb") as dst:
        shutil.copyfileobj(src, dst)
    market.pop(("nba", "noodds"))
    market[("nba", "lateodds")]["captured_at_utc"] = GAME.isoformat()
    market[("nba", "swapped")].update(home_team="AWY", away_team="HOM")
    market[("nfl", "partial")]["total_captured_at_utc"] = GAME.isoformat()
    monkeypatch.setattr(exporter, "load_market_lines", lambda _: market)
    report = export_scorecard(tmp_path, now=NOW).read_text()
    assert "## Game Lines (ATS & O/U)" in report
    assert "| NBA ATS | 2-0-1 · 100% | 1-0-1 · 100% |" in report
    assert "| NBA O/U | 1-1-1 · 50% | 1-0-1 · 100% |" in report
    assert "| NFL ATS | 1-1-0 · 50% | 1-1-0 · 50% |" in report
    assert "| NFL O/U | 1-0-0 · 100% | 1-0-0 · 100% |" in report
    # A fresh archived -4.5 changes a baseline over to an under; the late
    # capture for another game is ignored even after its final is known.
    from scripts.nfl_weather_archive import WEATHER_ARCHIVE
    for event, capture in (("totalunder", pre), ("partial", GAME)):
        market[("nfl", event)].update(market_total=40, total_captured_at_utc=pre.isoformat())
    (tmp_path / WEATHER_ARCHIVE).write_text(json.dumps({
        event: {**market[("nfl", event)], "captured_at_utc": capture.isoformat(),
                "source": "Open-Meteo", "tag": "⚠️ WIND 22mph / RAIN", "total_adjustment": -4.5}
        for event, capture in (("totalunder", pre), ("partial", GAME))
    }))
    adjusted = export_scorecard(tmp_path, now=NOW).read_text()
    assert "| NFL O/U | 1-1-0 · 50% | 1-1-0 · 50% |" in adjusted
    assert "| NFL ATS | 1-1-0 · 50% | 1-1-0 · 50% |" in adjusted
    assert "| PTS | v2 | 0 | — | — | N/A (0) |" in report


def test_game_line_deltas_and_settlement_do_not_guess_missing_lines():
    from scripts.game_line_grading import game_line_deltas, settle_game_line

    fair = {"fair_home_spread": -4.5, "projected_total": 230}
    assert game_line_deltas(fair, {"market_home_spread": -2.5, "market_total": 232}) == (2, -2)
    assert game_line_deltas(fair, {"market_home_spread": float("nan"), "market_total": None}) == (None, None)
    assert settle_game_line(2, 0) == "P"
    assert settle_game_line(-2, 0) == "P"
    assert settle_game_line(0, 0) is None
    assert settle_game_line(-2, None) is None
    assert settle_game_line(-2, -1) == "W"
    assert settle_game_line(-2, 1) == "L"


def test_v5_matches_exact_graded_v4_revisions_including_pa(tmp_path):
    capture = (GAME - timedelta(hours=3)).isoformat()
    v5 = "opportunity-rate-v5-shadow"
    _archive(tmp_path, "opportunity_rate_v4_shadow.sqlite.gz", [
        _snapshot("pts", version=V4, projected=18, capture=capture),
        _snapshot("ast", version=V4, market="AST", projected=6, capture=capture),
        _snapshot("later", version=V4, projected=99, capture=capture,
                  projection=GAME - timedelta(hours=1)),
    ], [_result("pts", 20), _result("ast", 8), _result("later", 20)])

    def child(label, market, projected, parent, event="game"):
        row = _snapshot(label, version=v5, market=market, projected=projected,
                        event=event, capture=capture, projection=GAME - timedelta(minutes=90))
        metadata = json.loads(row[-1])
        metadata["v4_snapshot_id"] = parent
        return (*row[:-1], json.dumps(metadata))

    _archive(tmp_path, "opportunity_rate_v5_shadow.sqlite.gz", [
        child("pts5", "PTS", 21, "pts"), child("ast5", "AST", 7, "ast"),
        child("wrong", "PTS", 99, "pts", event="another-game"),
    ], [_result("pts5", 20), _result("ast5", 8), _result("wrong", 20)])
    report = export_scorecard(tmp_path, now=NOW).read_text()
    prior, matched = report.split("### NBA matched · v4 vs v5 shadow")
    assert "### NBA matched · v3-pregame vs v4" in prior
    assert "| PTS | 1 | 2.00 | 1.00 | -1.00 | +2.00 | -1.00 |" in matched
    assert "| AST | 1 | 2.00 | 1.00 | -1.00 | +2.00 | +1.00 |" in matched
    assert "| PA | 1 | 4.00 | 0.00 | -4.00 | +4.00 | +0.00 |" in matched
    assert "| REB | 0 | — | — | — | — | — |" in matched


def test_propline_direction_combo_and_cushion(tmp_path, monkeypatch):
    import scripts.export_prop_scorecard as scorecard

    _archive(tmp_path, "opportunity_rate_v4_shadow.sqlite.gz", [
        _snapshot("pts", version=V4, projected=10, capture=NOW.isoformat()),
        _snapshot("ast", version=V4, market="AST", projected=5, capture=NOW.isoformat()),
        _snapshot("reb", version=V4, market="REB", projected=3.8),
        _snapshot("push", version=V4, market="REB", player="q", projected=2),
    ], [_result("pts", 11), _result("ast", 4), _result("reb", 3), _result("push", 3)])

    def quote(market, line, **fields):
        return dict({
            "league": "nba", "event_id": "game", "player_id": "p", "market": market,
            "line": line, "start_at": GAME.isoformat(), "book": "fanduel",
            "captured_at": (GAME - timedelta(minutes=10)).isoformat(),
        }, **fields)

    monkeypatch.setattr(scorecard, "load_props", lambda root: [
        quote("PA", 13),
        quote("PA", 16, captured_at=GAME.isoformat()),  # post-tip is never eligible
        quote("PA", 16, event_id="different"),
        quote("PA", 16, start_at=(GAME + timedelta(hours=1)).isoformat()),
        quote("PA", 16, book="draftkings"),
        quote("REB", 4.5),
        quote("REB", 3, player_id="q"),
        quote("AST", 5),  # projection ties are not picks
    ])
    report = export_scorecard(tmp_path, now=NOW).read_text()
    assert "| PA | v4 | 1 | 0.00 | +0.00 | 100% (1) |" in report
    assert "| REB | v4 | 2 | 0.90 | +0.10 | 100% (1) |" in report
    assert "| AST | v4 | 1 | 1.00 | -1.00 | N/A (0) |" in report
    assert "| All | Under | 1-0-1 | 100% |" in report
    assert "| Qualified | Under | 1-0-1 | 100% |" in report
    assert "| Qualified | Over | 1-0-0 | 100% |" in report


def test_cushion_stat_splits_and_actual_propline_roi(tmp_path):
    """Grade the exact selected quote and side; no synthetic or borrowed odds."""
    from scripts.collect_propline_props import ARCHIVE

    capture = (GAME - timedelta(hours=3)).isoformat()
    cases = [
        # A 0.9 REB cushion is still legacy Qualified (< new 1.2 guardrail).
        ("over_win", "REB", 5.4, 6),
        ("over_loss", "REB", 6, 4),
        ("over_push", "REB", 7, 5),
        ("missing_price", "REB", 7, 8),
        ("under_win", "REB", 3, 2),
        ("under_loss", "REB", 3, 6),
        ("invalid_price", "AST", 2, 6),
        ("small_gap", "AST", 4.6, 5),
        ("combo", "PTS", 12, 16),
        ("combo", "AST", 6, 4),
    ]
    snapshots = [_snapshot(f"{pid}_{market}", player=pid, market=market,
                           version=V4, projected=projection, capture=capture)
                 for pid, market, projection, _ in cases]
    results = [_result(f"{pid}_{market}", actual) for pid, market, _, actual in cases]
    # A documented older payload line is still eligible for accuracy/direction,
    # but is not an archived PropLine quote and cannot contribute to ROI.
    snapshots.append(_snapshot("payload_only", market="PRA", player="payload_only",
                               projected=20, version=V4, book="fd", line=23))
    results.append(_result("payload_only", 22))
    _archive(tmp_path, "opportunity_rate_v4_shadow.sqlite.gz", snapshots, results)

    def quote(player, market, line, over, under, **fields):
        return dict({"league": "nba", "event_id": "game", "player_id": player,
                     "market": market, "line": line, "start_at": GAME.isoformat(),
                     "book": "fanduel", "captured_at": (GAME - timedelta(minutes=10)).isoformat(),
                     "over_price": over, "under_price": under}, **fields)

    rows = [
        quote("over_win", "REB", 4.5, 150, -200),
        quote("over_loss", "REB", 4.5, -125, 200),
        quote("over_push", "REB", 5, 110, -130),
        quote("missing_price", "REB", 5, None, -105),
        # Do not take the price from an older quote, a different book, a
        # different line, or the live market when the selected price is missing.
        quote("missing_price", "REB", 5, 400, -105,
              captured_at=(GAME - timedelta(minutes=20)).isoformat()),
        quote("missing_price", "REB", 5, 300, -105, book="draftkings"),
        quote("missing_price", "REB", 7.5, 200, -105, captured_at=GAME.isoformat()),
        quote("under_win", "REB", 4.5, 200, -200),
        quote("under_loss", "REB", 4.5, -125, 105),
        quote("invalid_price", "AST", 4.5, -120, 99),
        quote("small_gap", "AST", 4.5, -125, 100),
        quote("combo", "PA", 20.5, 115, -125),
        # Do not infer a combined line/price from component markets.
        quote("combo", "PTS", 15.5, 150, -110),
    ]
    with gzip.open(tmp_path / ARCHIVE, "wt", encoding="utf-8") as archive:
        json.dump(rows, archive)

    report = export_scorecard(tmp_path, now=NOW).read_text()
    assert "Legacy Qualified: ≥2.0 PRA/PA or ≥0.7 REB/AST" in report
    assert "flat 1 unit risked per priced pick" in report
    assert "| REB | Qualified | Over | 2-1-1 | 67% | 3 | +0.50 | +16.7% |" in report
    assert "| REB | Qualified | Under | 1-1-0 | 50% | 2 | -0.50 | -25.0% |" in report
    assert "| AST | All | Over | 1-0-0 | 100% | 1 | +0.80 | +80.0% |" in report
    assert "| AST | Qualified | Over | 0-0-0 | N/A | 0 | N/A | N/A |" in report
    assert "| AST | Qualified | Under | 0-1-0 | 0% | 0 | N/A | N/A |" in report
    assert "| PA | Qualified | Under | 1-0-0 | 100% | 1 | +0.80 | +80.0% |" in report
    assert "| PRA | Qualified | Under | 1-0-0 | 100% | 0 | N/A | N/A |" in report
    assert "| Qualified | Over | 2-1-1 | 67% | 3 | +0.50 | +16.7% |" in report
    assert "| All | Over | 3-1-1 | 75% | 4 | +1.30 | +32.5% |" in report
    assert "| Qualified | Under | 3-2-0 | 60% | 3 | +0.30 | +10.0% |" in report


def test_v5_direction_uses_same_archived_quote_as_v4(tmp_path, monkeypatch):
    from scripts import export_prop_scorecard as scorecard

    capture = (GAME - timedelta(hours=3)).isoformat()
    v5 = "opportunity-rate-v5-shadow"
    _archive(tmp_path, "opportunity_rate_v4_shadow.sqlite.gz", [
        _snapshot("v4reb", version=V4, market="REB", projected=4, capture=capture),
    ], [_result("v4reb", 6)])
    child = _snapshot("v5reb", version=v5, market="REB", projected=5,
                      capture=capture, projection=GAME - timedelta(minutes=90))
    metadata = json.loads(child[-1])
    metadata["v4_snapshot_id"] = "v4reb"
    _archive(tmp_path, "opportunity_rate_v5_shadow.sqlite.gz", [
        (*child[:-1], json.dumps(metadata)),
    ], [_result("v5reb", 6)])
    monkeypatch.setattr(scorecard, "load_props", lambda _: [{
        "league": "nba", "event_id": "game", "player_id": "p", "market": "REB",
        "line": 4.5, "over_price": -110, "under_price": -105, "book": "fanduel",
        "start_at": GAME.isoformat(), "captured_at": (GAME - timedelta(minutes=10)).isoformat(),
    }])
    report = export_scorecard(tmp_path, now=NOW).read_text()
    assert "| REB | v4 | 1 | 2.00 | +2.00 | 0% (1) |" in report
    assert "| REB | v5 | 1 | 1.00 | +1.00 | 100% (1) |" in report
