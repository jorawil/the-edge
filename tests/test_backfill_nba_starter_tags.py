"""Safety and idempotency tests for the NBA starter-tag enrichment."""
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backfill_nba_starter_tags.py"
SPEC = importlib.util.spec_from_file_location("backfill_nba_starter_tags", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def _store(path: Path, games: dict) -> Path:
    target = path / "nba" / "games.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"games": games}, indent=1) + "\n", encoding="utf-8")
    return target


def _game(players):
    return {
        "date_utc": "2026-11-02T00:00:00Z",
        "status": "Final",
        "scores": {"AWY": 101, "HOM": 99},
        "players": players,
        "source": "ESPN existing",
    }


def _summary():
    return {
        "boxscore": {
            "players": [
                {"team": {"abbreviation": "HOM"}, "statistics": [{
                    "name": "starters", "keys": ["points"], "athletes": [
                        {"athlete": {"displayName": "Starter", "id": "1"},
                         "stats": ["24"], "didNotPlay": False, "starter": True},
                        {"athlete": {"displayName": "Bench", "id": "2"},
                         "stats": ["8"], "didNotPlay": False, "starter": False},
                        {"athlete": {"displayName": "DNP", "id": "3"},
                         "stats": [], "didNotPlay": True, "starter": False},
                    ],
                }]},
            ],
            "teams": [],
        }
    }


def test_strictly_additive_preserves_stats_scores_and_existing_boolean_tags(tmp_path):
    original = _game([
        {"team": "HOM", "player": "Starter", "athlete_id": "1",
         "starter": True, "dnp": False, "stats": {"points": "24", "rebounds": "5"}},
        {"team": "HOM", "player": "Bench", "athlete_id": "2",
         "starter": None, "dnp": False, "stats": {"points": "8"}},
        {"team": "HOM", "player": "DNP", "athlete_id": "3",
         "starter": None, "stats": {}},
    ])
    path = _store(tmp_path, {"game-1": original})
    before = json.loads(path.read_text(encoding="utf-8"))["games"]["game-1"]
    report = MODULE.run(tmp_path, MODULE.dt.date(2026, 10, 1),
                        fetcher=lambda _url: _summary(), delay_seconds=0)
    after = json.loads(path.read_text(encoding="utf-8"))["games"]["game-1"]

    assert report["patched"] == 1
    assert report["newly_tagged_player_rows"] == 2
    assert after["scores"] == before["scores"]
    assert after["date_utc"] == before["date_utc"]
    assert after["source"] == before["source"]
    assert after["players"][0] == before["players"][0]
    assert after["players"][1]["starter"] is False
    assert after["players"][1]["dnp"] is False
    assert after["players"][1]["stats"] == {"points": "8"}
    assert after["players"][2]["starter"] is False
    assert after["players"][2]["dnp"] is True
    assert after["players"][2]["stats"] == {}


def test_idempotent_rerun_does_not_fetch_or_change_file(tmp_path):
    path = _store(tmp_path, {"game-1": _game([
        {"team": "HOM", "player": "Starter", "athlete_id": "1",
         "starter": True, "dnp": False, "stats": {"points": "24"}},
    ])})
    before = path.read_bytes()
    calls = []
    report = MODULE.run(tmp_path, MODULE.dt.date(2026, 10, 1),
                        fetcher=lambda url: calls.append(url), delay_seconds=0)
    assert report["already_tagged"] == 1
    assert report["patched"] == 0
    assert calls == []
    assert path.read_bytes() == before


def test_dry_run_makes_zero_file_changes(tmp_path):
    path = _store(tmp_path, {"game-1": _game([
        {"team": "HOM", "player": "Starter", "athlete_id": "1",
         "starter": None, "dnp": None, "stats": {"points": "24"}},
    ])})
    before = path.read_bytes()
    report = MODULE.run(tmp_path, MODULE.dt.date(2026, 10, 1),
                        fetcher=lambda _url: _summary(), dry_run=True, delay_seconds=0)
    assert report["patched"] == 1
    assert report["data_written"] is False
    assert path.read_bytes() == before


def test_skips_nonfinal_and_pre_range_games(tmp_path):
    games = {
        "old": _game([{"athlete_id": "1", "starter": None}]),
        "scheduled": {**_game([{"athlete_id": "1", "starter": None}]), "status": "Scheduled",
                      "date_utc": "2026-11-03T00:00:00Z"},
    }
    games["old"]["date_utc"] = "2026-09-30T00:00:00Z"
    _store(tmp_path, games)
    calls = []
    report = MODULE.run(tmp_path, MODULE.dt.date(2026, 10, 1),
                        fetcher=lambda url: calls.append(url), delay_seconds=0)
    assert report["games_in_range"] == 0
    assert calls == []


def test_preserves_existing_boolean_starter_even_if_source_disagrees(tmp_path):
    path = _store(tmp_path, {"game-1": _game([
        {"team": "HOM", "player": "Bench", "athlete_id": "2",
         "starter": True, "dnp": None, "stats": {"points": "8"}},
        {"team": "HOM", "player": "Starter", "athlete_id": "1",
         "starter": None, "dnp": False, "stats": {"points": "24"}},
    ])})
    MODULE.run(tmp_path, MODULE.dt.date(2026, 10, 1),
               fetcher=lambda _url: _summary(), delay_seconds=0)
    row = json.loads(path.read_text(encoding="utf-8"))["games"]["game-1"]["players"][0]
    assert row["starter"] is True
    assert row["dnp"] is False


def test_unambiguous_athlete_id_matching_and_no_stat_mutation(tmp_path):
    path = _store(tmp_path, {"game-1": _game([
        {"team": "HOM", "player": "Starter", "athlete_id": "1",
         "starter": None, "dnp": False, "stats": {"points": "24"}},
    ])})
    MODULE.run(tmp_path, MODULE.dt.date(2026, 10, 1),
               fetcher=lambda _url: _summary(), delay_seconds=0)
    row = json.loads(path.read_text(encoding="utf-8"))["games"]["game-1"]["players"][0]
    assert row["starter"] is True
    assert row["stats"] == {"points": "24"}
