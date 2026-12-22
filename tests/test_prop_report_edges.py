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
