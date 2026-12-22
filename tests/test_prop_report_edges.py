from datetime import datetime, timezone

from scripts.prop_report_edges import top_edges

NOW = datetime(2026, 12, 20, 20, tzinfo=timezone.utc)
START = "2026-12-20T21:00:00Z"


def player(**kw):
    return {"event_id": "one", "player_id": "99", "name": "Éric Example",
            "team": "A", "start_at": START, "values": {}, **kw}


def quote(market, line, **kw):
    return {"event_id": "one", "league": "nba", "market": market, "line": line,
            "book": "fanduel", "captured_at": "2026-12-20T19:00:00Z", "start_at": START,
            "player": "Eric Example", "under_price": -108, **kw}


def test_nba_top_edges_excludes_points_and_carries_context():
    p = player(values={"PTS": 40, "PRA": 30, "AST": 5.2, "PA": 17},
               spread=-9.5, flags=["B2B", "DAY_TO_DAY", "ROLE FLIP"])
    rows = top_edges("nba", [p], [
        quote("PTS", 20), quote("PRA", 26), quote("AST", 4.5), quote("PA", 18)
    ], NOW)
    assert [row[2] for row in rows] == ["PRA", "AST"]
    assert rows[0][5:7] == ("2.0×", "+4.0")
    assert rows[0][-1] == "⚠️ BLOWOUT, B2B, DAY_TO_DAY, ROLE FLIP"


def test_nfl_top_edges_excludes_passing_overs_but_accepts_unders():
    p = player(values={"PASS_YDS": 230, "REC_YDS": 38}, flags=["⚠️ BACKUP QB"])
    assert not top_edges("nfl", [p], [quote("PASS_YDS", 200, league="nfl")], NOW)
    rows = top_edges("nfl", [p], [quote("PASS_YDS", 245, league="nfl")], NOW)
    assert rows[0][3:5] == ("Under", "245 (FD) -108")
    assert rows[0][-1] == "⚠️ BACKUP QB"


def test_rejects_ambiguous_names_invalid_ids_reschedules_and_future_quotes():
    p = player(values={"REB": 5})
    assert not top_edges("nba", [p, player(player_id="10")], [quote("REB", 4)], NOW)
    assert not top_edges("nba", [p], [quote("REB", 4, player_id="10")], NOW)
    assert not top_edges("nba", [p], [quote("REB", 4, start_at="2026-12-20T22:00:00Z")], NOW)
    assert not top_edges("nba", [p], [quote("REB", 4, captured_at=START)], NOW)


def test_single_best_book_and_cap():
    players = [player(player_id=str(i), name=f"Player {i:02}", values={"REB": 5})
               for i in range(15)]
    odds = [quote("REB", 3, player_id=str(i), book="draftkings") for i in range(15)]
    odds += [quote("REB", 4, player_id="0")]
    rows = top_edges("nba", players, odds, NOW)
    assert len(rows) == 10
    assert rows[0][0] == "Player 01"
    assert top_edges("nba", players[:1], odds, NOW)[0][4] == "4 (FD)"


def test_nba_renderer_uses_matched_v4_after_fair_lines(tmp_path, monkeypatch):
    from scripts import export_daily_reports as export

    games = [{"sport": "nba", "event_id": "one", "away_team": "B", "home_team": "A",
              "scheduled_start_utc": START, "fair_home_spread": -2.0, "projected_total": 220}]
    forecasts = [{"event_id": "one", "player_id": "99", "market": "AST", "team": "A",
                  "player_name": "Éric Example", "projected_value": 3.5,
                  "projected_opportunity": 30}]
    odds = {("nba", "one"): {**games[0], "market_home_spread": -9.5,
                             "captured_at_utc": "2026-12-20T19:00:00Z"}}
    monkeypatch.setattr(export, "_forecast_rows",
                        lambda root, archive, *rest, **kwargs: forecasts if archive == "forecast_archive.sqlite.gz" else [])
    monkeypatch.setattr(export, "_game_rows", lambda *args: games)
    monkeypatch.setattr(export, "_read_nba_minutes", lambda *args: {"99": 30})
    monkeypatch.setattr(export, "_nba_matched_v4", lambda *args: ({("one", "99", "AST"): 6.2}, {}, {}, False))
    monkeypatch.setattr(export, "load_market_lines", lambda *args: odds)
    monkeypatch.setattr(export, "load_props", lambda *args: [
        quote("AST", 5.5), quote("PTS", 5.5),
    ])
    report = export._nba_report(tmp_path, NOW.date(), NOW)
    assert report.index("## Fair game lines") < report.index("## Top Edges") < report.index("## B @ A")
    assert "| Éric Example | A | AST | Over | 5.5 (FD) | 1.0× | +0.7 | ⚠️ BLOWOUT |" in report


def test_market_gap_quarantines_backup_rb_without_hiding_other_qualified_props():
    from scripts.prop_report_edges import screen_edges

    backup = player(values={"RUSH+REC": 97.4, "RUSH_YDS": 68.5, "REC_YDS": 27.5,
                            "PASS_YDS": 300})
    edges, outliers = screen_edges("nfl", [backup], [
        quote("RUSH+REC", 29.5, league="nfl"),
        quote("RUSH_YDS", 11.5, league="nfl"),
        quote("REC_YDS", 14.0, league="nfl"),
        quote("PASS_YDS", 150, league="nfl"),
    ], NOW)
    assert [row[2] for row in edges] == ["REC_YDS"]  # absolute gap below 15
    assert [row[2] for row in outliers] == ["RUSH_YDS", "RUSH+REC"]
    assert outliers[1][3:] == ("97.4", "29.5 (FD)", "+67.9")


def test_outlier_floor_and_strict_ratio_with_preferred_book_for_both_directions():
    from scripts.prop_report_edges import screen_edges

    p = player(values={"REB": 5, "AST": 7, "PRA": 14, "PA": 6})
    edges, outliers = screen_edges("nba", [p], [
        quote("REB", 2.5),  # exactly 2.5 absolute, > 40%
        quote("AST", 5),    # exactly 40%, < 2.5 absolute
        quote("PRA", 10),   # exactly 40%, exactly 4.0 absolute
        quote("PA", 11),    # under by 5, >40%
        quote("REB", 4, book="draftkings"),  # do not dodge quarantine via alternate book
    ], NOW)
    assert {row[2] for row in edges} == {"AST", "PRA"}
    assert {row[2] for row in outliers} == {"REB", "PA"}
    assert next(row for row in outliers if row[2] == "REB")[4] == "2.5 (FD)"
    assert next(row for row in outliers if row[2] == "PA")[-1] == "-5.0"


def test_quarantine_note_is_capped_and_does_not_hide_when_no_edges(tmp_path, monkeypatch):
    from scripts import export_daily_reports as export

    players = [player(player_id=str(i), name=f"Quarantined {i}", values={"AST": 9})
               for i in range(7)]
    monkeypatch.setattr(export, "load_props", lambda *args: [
        quote("AST", 2.5, player_id=str(i)) for i in range(7)
    ])
    lines = []
    export._top_prop_table(lines, tmp_path, "nba", players, NOW)
    assert "No qualified pregame prop lines." in lines
    assert "⚠️ Quarantined Outliers (7): >40% market gap — verify role." in lines
    assert len([line for line in lines if line.startswith("| Quarantined ")]) == 5
    assert "… 2 more quarantined." in lines
