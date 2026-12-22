import json
from datetime import date, datetime, timezone

from scripts import export_daily_reports as exporter


def test_promoted_v4_requires_exact_parent_and_verified_lineup(tmp_path, monkeypatch):
    stamp = "2026-12-05T19:00:00Z"
    captured = "2026-12-05T18:55:00Z"
    players = [
        ("1", "Real Starter", "starter", "ACTIVE", stamp),
        ("2", "High Minute Bench", "bench", "ACTIVE", stamp),
        ("3", "Inactive Starter", "starter", "OUT", stamp),
        ("4", "Stale Parent", "starter", "ACTIVE", "2026-12-05T18:00:00Z"),
        ("5", "Morning Only", "starter", "ACTIVE", stamp),
        ("6", "Wrong Parent ID", "starter", "ACTIVE", stamp),
        ("7", "Old Lineup Capture", "starter", "ACTIVE", stamp),
    ]
    row_map = {exporter.MODEL_V3_PREGAME: [], exporter.MODEL_V3: [], exporter.MODEL_V4: [], exporter.MODEL_V2: []}
    lineups = []
    for pid, name, role, status, parent in players:
        lineups.append({"espn_event_id": "game", "espn_athlete_id": pid, "team_abbr": "ATL",
                        "slate_date_et": "2026-12-05", "source": "ESPN", "is_pregame": 1,
                        "tipoff_utc": "2026-12-05T23:00:00Z",
                        "expected_role": role, "injury_status": status, "captured_at_utc": captured})
        for market, old, new in (("PTS", 20, 22), ("REB", 8, 9.5), ("AST", 6, 7.5), ("PRA", 35, 39)):
            old_version = exporter.MODEL_V3 if pid == "5" else exporter.MODEL_V3_PREGAME
            common = {"event_id": "game", "player_id": pid, "player_name": name, "team": "ATL",
                      "market": market, "event_start": "2026-12-05T23:00:00Z", "projection_at": stamp, "projected_opportunity": 31}
            row_map[exporter.MODEL_V2].append({
                **common, "model_version": exporter.MODEL_V2, "projected_value": old if market != "REB" else 7,
            })
            row_map[old_version].append({
                **common, "model_version": old_version, "projected_value": old, "snapshot_id": f"{pid}-{market}",
            })
            row_map[exporter.MODEL_V4].append({
                **common, "model_version": exporter.MODEL_V4, "projected_value": new,
                "payload_json": json.dumps({"v3_projection_at": parent, "lineup_captured_at": captured if pid != "7" else "2026-12-05T18:15:00Z",
                                            "v3_snapshot_id": f"{pid}-{market}" if pid != "6" else "wrong"}),
            })
    monkeypatch.setattr(exporter, "_forecast_rows",
                        lambda root, archive, sport, versions, day, end, **kwargs: [
                            row for version in versions for row in row_map.get(version, [])
                        ])
    monkeypatch.setattr(exporter, "_lineup_history", lambda *args: lineups)
    monkeypatch.setattr(exporter, "_game_rows", lambda *args: [])
    now = datetime(2026, 12, 5, 21, tzinfo=timezone.utc)
    report = exporter._nba_report(tmp_path, date(2026, 12, 5), now)
    table, gaps = report.split("## v2 vs v4 gaps")
    assert "## v3 vs v4 gaps" not in report
    assert "Player projections: opportunity-rate-v4" in table
    assert "| PTS (v2/v4) |" in table
    assert "| Real Starter | ATL | STARTER | 31 | 20/22 | 7/9.5 | 6/7.5 | 35/39 | 26.0/29.5 |" in table
    assert "Real Starter REB: v2 7 vs v4 9.5 (Δ +2.5)" in gaps
    assert "Real Starter AST" not in gaps and "Real Starter PTS" not in gaps
    assert "High Minute Bench REB:" in gaps
    assert not any(name in gaps for _, name, *_ in players[2:])
    assert "Inactive Starter" not in table
    for _, name, *_ in players[3:]:
        assert f"| {name} | ATL | STARTER | 31 | 20/— | 7/— | 6/— | 35/— |" in table
    row_map[exporter.MODEL_V4].clear()
    no_v4 = exporter._nba_report(tmp_path, date(2026, 12, 5), now)
    assert "no matching v4 pregame snapshots yet; v2 only" in no_v4
    assert "No PTS, REB, or AST gaps above threshold." in no_v4


def test_bad_v4_archive_does_not_break_existing_report(tmp_path, monkeypatch):
    def rows(root, archive, *args, **kwargs):
        if archive == "opportunity_rate_v4_shadow.sqlite.gz":
            raise OSError("not a valid archive")
        return []

    monkeypatch.setattr(exporter, "_forecast_rows", rows)
    now = datetime(2026, 12, 5, 21, tzinfo=timezone.utc)
    report = exporter._nba_report(tmp_path, date(2026, 12, 5), now)
    assert "No games scheduled." in report
    assert "## v2 vs v4 gaps" in report and "v4 archive unavailable; v2 only" in report


def test_export_marks_failed_v4_refresh_without_hiding_nba_report(tmp_path):
    from scripts.export_daily_reports import main

    assert main(["--root", str(tmp_path), "--league", "nba", "--date", "2026-12-10",
                 "--v4-refresh-failed"]) == 0
    report = (tmp_path / "reports" / "today_nba.md").read_text()
    assert "## Fair game lines" in report
    assert "no matching v4 pregame snapshots yet; v2 only; v4 refresh failed" in report
