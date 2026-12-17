from __future__ import annotations

import json
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from betting_model import forecast_archive
from betting_model.opportunity_rate_v3 import EASTERN
from scripts import run_opportunity_rate_v5_shadow as v5
from scripts.collect_nba_pregame_lineups import SnapshotRow, append_snapshots


@pytest.mark.parametrize(("minutes", "b2b", "starter", "blowout", "expected"), [
    (30, True, False, True, .05),
    (29.99, True, True, False, 0),
    (29, False, True, True, .06),
    (34, True, True, True, .10),
    (None, True, False, False, 0),
])
def test_minutes_penalty(minutes, b2b, starter, blowout, expected):
    assert v5.minutes_penalty(minutes, back_to_back=b2b, starter=starter,
                              blowout=blowout) == pytest.approx(expected)


def test_configurable_penalties_stay_under_hard_cap():
    assert v5.minutes_penalty(32, back_to_back=True, starter=True, blowout=True,
                              b2b_penalty=.02, blowout_penalty=.03) == pytest.approx(.05)
    assert v5.minutes_penalty(32, back_to_back=True, starter=True, blowout=True,
                              b2b_penalty=.12, max_penalty=.20) == .10


def test_exact_pregame_parent_only_and_immutable_rerun(tmp_path, monkeypatch):
    now = datetime(2026, 12, 16, 19, tzinfo=timezone.utc)
    start = now + timedelta(hours=3)
    day = start.astimezone(EASTERN).date()
    capture = now - timedelta(minutes=15)
    stale = capture - timedelta(minutes=20)
    parent, destination, lineups = (tmp_path / name for name in ("v4.db", "v5.db", "lineup.db"))
    monkeypatch.setattr(v5, "_utc_now", lambda: now)
    monkeypatch.setattr(forecast_archive, "_now", lambda: now)
    monkeypatch.setitem(sys.modules, "scripts.nba_context", SimpleNamespace(
        team_key=lambda team: team,
        game_context=lambda *args, **kwargs: {"1": {"b2b_teams": {"AAA"}, "blowout": True}},
    ))
    append_snapshots(lineups, [
        SnapshotRow(capture.isoformat(), day.isoformat(), "1", start.isoformat(), team,
                    pid, pid, "ACTIVE", "", "starter", "confirmed_pregame", "ESPN",
                    True, capture.isoformat())
        for team, pid in (("AAA", "a"), ("BBB", "b"))
    ])

    def add_parent(lineup_time):
        ids = {}
        for market, value in (("PTS", 20), ("REB", 9), ("AST", 5), ("PRA", 34)):
            result = forecast_archive.archive_forecast({
                "sport": "nba", "event_id": "1", "event_start": start.isoformat(),
                "player_id": "a", "player_name": "A", "team": "AAA", "opponent": "BBB",
                "market": market, "projected_value": value, "projected_opportunity": 30,
                "model_version": v5.PARENT_VERSION, "projection_at": now.isoformat(),
                "source": "fixture v4", "n_history": 5, "n_opportunity": 5,
                "lineup_captured_at": lineup_time.isoformat(),
            }, parent)
            assert result["ok"]
            ids[market] = result["snapshot_id"]
        return ids

    add_parent(stale)
    assert not v5.generate(tmp_path, destination, parent, lineups, day)
    assert not destination.exists()
    now += timedelta(seconds=1)
    ids = add_parent(capture)
    original = parent.read_bytes(), lineups.read_bytes()
    now += timedelta(seconds=1)
    assert v5.generate(tmp_path, destination, parent, lineups, day) == {"1": 4}
    assert not v5.generate(tmp_path, destination, parent, lineups, day)
    assert (parent.read_bytes(), lineups.read_bytes()) == original
    with closing(v5._read_only(destination)) as conn:
        rows = list(conn.execute("SELECT * FROM forecast_snapshots"))
    assert len(rows) == 4
    values = {row["market"]: row["projected_value"] for row in rows}
    assert values == pytest.approx({"PTS": 18, "REB": 8.1, "AST": 4.5, "PRA": 30.6})
    assert values["PTS"] + values["AST"] == 22.5
    for row in rows:
        payload = json.loads(row["payload_json"])
        assert payload["v4_snapshot_id"] == ids[row["market"]]
        assert payload["v4_projection_at"] and payload["lineup_captured_at"] == capture.isoformat()
        assert row["projected_opportunity"] == 27
        assert row["model_version"] == v5.MODEL_VERSION
    with pytest.raises(ValueError, match="must not be a source archive"):
        v5.generate(tmp_path, parent, parent, lineups, day)
