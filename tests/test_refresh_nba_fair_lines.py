import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

from scripts.collect_nba_pregame_lineups import SnapshotRow, append_snapshots
from scripts.refresh_nba_fair_lines import refresh


def test_refresh_uses_latest_out_and_real_timestamp_without_late_or_unobserved_data(tmp_path):
    day = date(2026, 12, 17)
    start = datetime(2026, 12, 18, 2, tzinfo=timezone.utc)
    archive, lineup = tmp_path / "games.sqlite", tmp_path / "lineup.sqlite"
    d = tmp_path / "nba"
    d.mkdir()
    games = []
    for i in range(1, 6):
        tip = start - timedelta(days=i)
        games.append({"id": str(i), "date_utc": tip.isoformat(), "status": "Final",
                      "retrieved_at": (tip + timedelta(hours=3)).isoformat(),
                      "home": "HOM", "scores": {"HOM": 110, "AWY": 110},
                      "players": [{"team": "HOM", "athlete_id": "1", "stats": {"points": 25}}]})
    games.append({**games[0], "id": "future-observation",
                  "retrieved_at": (start + timedelta(hours=2)).isoformat(),
                  "players": [{"team": "HOM", "athlete_id": "1", "stats": {"points": 99}}]})
    (d / "games.json").write_text(json.dumps(games))
    event = {"id": "game", "date": start.isoformat(), "status": {"type": {"state": "pre"}},
             "competitions": [{"competitors": [
                 {"homeAway": "home", "team": {"abbreviation": "HOM"}},
                 {"homeAway": "away", "team": {"abbreviation": "AWY"}},
             ]}]}
    def slate(sport, *args):
        assert sport == "nba"
        return [event]

    def capture(when, status):
        append_snapshots(lineup, [
            SnapshotRow(when.isoformat(), day.isoformat(), "game", start.isoformat(), team, pid,
                        pid, flag, "", "starter", "confirmed_pregame", "ESPN", True, when.isoformat())
            for team, pid, flag in (("HOM", "1", status), ("AWY", "2", "ACTIVE"))
        ])

    morning = start - timedelta(hours=9)
    evening = start - timedelta(hours=2)
    capture(morning - timedelta(minutes=2), "ACTIVE")
    capture(evening - timedelta(minutes=2), "OUT")
    capture(evening - timedelta(minutes=1), "UNKNOWN")
    capture(evening + timedelta(minutes=10), "ACTIVE")
    assert refresh(tmp_path, archive, lineup, day, clock=lambda: morning, schedule_reader=slate) == 1
    times = iter([evening, evening + timedelta(seconds=20)])
    assert refresh(tmp_path, archive, lineup, day, clock=lambda: next(times), schedule_reader=slate) == 1
    assert refresh(tmp_path, archive, lineup, day, clock=lambda: start, schedule_reader=slate) == 0
    with sqlite3.connect(archive) as conn:
        before, after = conn.execute("""
            SELECT fair_home_spread, projected_total, forecast_timestamp, payload_json
            FROM game_forecasts ORDER BY forecast_timestamp
        """).fetchall()
    assert round(after[0] - before[0], 3) == 3
    assert after[1] == before[1] - 3
    assert after[2] == evening.strftime("%Y-%m-%dT%H:%M:20Z")
    assert json.loads(after[3])["out_player_ids"] == {"HOM": ["1"], "AWY": []}
