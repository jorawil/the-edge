from datetime import datetime, timezone

import pytest

from betting_model.nfl_projection_context import (
    active_depth, recent_offensive_appearances, recent_rb_opportunity,
    reconcile_receiving_yards,
)


def test_rb_starter_return_recency_counts_negative_rushing_and_missing_receiving():
    games = {}
    for i, carries in enumerate((22, 23, 17, 1, 1)):
        players = [{"athlete_id": "backup", "team": "KC", "category": "rushing",
                    "stats": {"rushingAttempts": carries, "rushingYards": -2 if i == 3 else 4}},
                   {"athlete_id": "backup", "team": "KC", "category": "receiving",
                    "stats": {"receivingTargets": 4}}] if i < 4 else [
                        {"athlete_id": "backup", "team": "KC", "category": "rushing",
                         "stats": {"rushingAttempts": 1, "rushingYards": 4}}]
        games[str(i)] = {"season_type_id": 2, "date_utc": f"2026-12-0{i+1}T01:00:00Z", "players": players}
    games["future"] = {"season_type_id": 2, "date_utc": "2026-12-07T01:00:00Z", "players": [
        {"athlete_id": "backup", "team": "KC", "category": "rushing", "stats": {"rushingAttempts": 45}}]}
    games["dnp"] = {"season_type_id": 2, "date_utc": "2026-12-06T01:00:00Z", "players": [
        {"athlete_id": "backup", "team": "KC", "category": "rushing", "dnp": True,
         "stats": {"rushingAttempts": 0}}]}
    appearances = recent_offensive_appearances(games, "2026-12-06T12:00:00Z")[("backup", "KC")]
    assert [r["RUSH_YDS"] for r in appearances] == [1, 1]
    assert [r["REC_YDS"] for r in appearances] == [4, 0]
    history = [{"opportunity": n} for n in (22, 23, 17, 1, 1)]
    assert recent_rb_opportunity("RUSH_YDS", history, appearances) == pytest.approx(2.18)


def test_backup_qb_caps_receivers_proportionally_and_no_unknown_qb_guess():
    depth = active_depth({"qb1": ("QB", 0, "Out"), "qb2": ("QB", 1, "Questionable")}, set())
    rows = [{"player_id": "qb1", "market": "PASS_YDS", "projected_value": 280, "warnings": []},
            {"player_id": "qb2", "market": "PASS_YDS", "projected_value": 132.4, "warnings": []}]
    for i, value in enumerate((43.8, 42.7, 43.2, 25.4)):
        rows.append({"player_id": str(i), "market": "REC_YDS", "projected_value": value,
                     "projected_opportunity": 5, "projected_efficiency": value / 5, "warnings": []})
    assert reconcile_receiving_yards(rows, depth)
    catches = rows[2:]
    assert sum(r["projected_value"] for r in catches) == pytest.approx(132.4)
    assert catches[0]["projected_value"] / catches[1]["projected_value"] == pytest.approx(43.8 / 42.7)
    assert all(r["projected_opportunity"] * r["projected_efficiency"] == pytest.approx(r["projected_value"])
               for r in catches)
    assert all(r["receiver_yards_qb_id"] == "qb2" for r in catches)
    assert not reconcile_receiving_yards(rows, {})
    assert not reconcile_receiving_yards([rows[0], *catches], depth)
