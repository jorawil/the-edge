import json
from datetime import date, datetime, timezone

from scripts import export_daily_reports as exporter


def test_v4_gaps_match_source_and_include_only_current_starters(tmp_path, monkeypatch):
    stamp = "2026-12-05T19:00:00Z"
    captured = "2026-12-05T18:55:00Z"
    players = [
        ("1", "Real Starter", "starter", "ACTIVE", stamp),
        ("2", "High Minute Bench", "bench", "ACTIVE", stamp),
        ("3", "Inactive Starter", "starter", "OUT", stamp),
        ("4", "Stale Parent", "starter", "ACTIVE", "2026-12-05T18:00:00Z"),
        ("5", "Morning Only", "starter", "ACTIVE", stamp),
        ("6", "Wrong Parent ID", "starter", "ACTIVE", stamp),
    ]
    row_map = {exporter.MODEL_V3_PREGAME: [], exporter.MODEL_V3: [], exporter.MODEL_V4: []}
    lineups = {}
    for pid, name, role, status, parent in players:
        lineups[("game", pid)] = {"expected_role": role, "injury_status": status, "captured_at_utc": captured}
        for market, old, new in (("REB", 8, 9.5), ("AST", 6, 7.49), ("PRA", 35, 32.5)):
            old_version = exporter.MODEL_V3 if pid == "5" else exporter.MODEL_V3_PREGAME
            common = {"event_id": "game", "player_id": pid, "player_name": name, "team": "ATL",
                      "market": market, "projection_at": stamp, "projected_opportunity": 31}
            row_map[old_version].append({
                **common, "model_version": old_version, "projected_value": old, "snapshot_id": f"{pid}-{market}",
            })
            row_map[exporter.MODEL_V4].append({
                **common, "model_version": exporter.MODEL_V4, "projected_value": new,
                "payload_json": json.dumps({"v3_projection_at": parent, "lineup_captured_at": captured,
                                            "v3_snapshot_id": f"{pid}-{market}" if pid != "6" else "wrong"}),
            })
    monkeypatch.setattr(exporter, "_forecast_rows",
                        lambda root, archive, sport, versions, day, end: [
                            row for version in versions for row in row_map.get(version, [])
                        ])
    monkeypatch.setattr(exporter, "_lineup_rows", lambda root, day: lineups)
    monkeypatch.setattr(exporter, "_game_rows", lambda *args: [])
    now = datetime(2026, 12, 5, 21, tzinfo=timezone.utc)
    report = exporter._nba_report(tmp_path, date(2026, 12, 5), now)
    before, gaps = report.split("## v3 vs v4 gaps")
    assert "REB 8→9.5 (+1.5)" in gaps and "PRA 35→32.5 (-2.5)" in gaps
    assert "Real Starter" in gaps and " AST " not in gaps
    assert not any(name in gaps for _, name, *_ in players[1:])
    row_map[exporter.MODEL_V4].clear()
    no_shadow = exporter._nba_report(tmp_path, date(2026, 12, 5), now)
    assert no_shadow.split("## v3 vs v4 gaps")[0] == before
    assert "No matching v4 pregame snapshots yet." in no_shadow


def test_bad_v4_archive_does_not_break_existing_report(tmp_path, monkeypatch):
    def rows(root, archive, *args):
        if archive == "opportunity_rate_v4_shadow.sqlite.gz":
            raise OSError("not a valid archive")
        return []

    monkeypatch.setattr(exporter, "_forecast_rows", rows)
    now = datetime(2026, 12, 5, 21, tzinfo=timezone.utc)
    report = exporter._nba_report(tmp_path, date(2026, 12, 5), now)
    assert "No games scheduled." in report
    assert "## v2 vs v3 gaps" in report and "v4 shadow archive unavailable." in report


def test_export_marks_failed_v4_refresh_without_hiding_nba_report(tmp_path):
    from scripts.export_daily_reports import main

    assert main(["--root", str(tmp_path), "--league", "nba", "--date", "2026-12-10",
                 "--v4-refresh-failed"]) == 0
    report = (tmp_path / "reports" / "today_nba.md").read_text()
    assert "## Fair game lines" in report
    assert "## v3 vs v4 gaps\n\nv4 refresh failed; showing saved matches only." in report
