import gzip
import importlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from betting_model import forecast_archive
from betting_model.opportunity_rate_v3 import PREGAME_MODEL_VERSION, project_opportunity_rate_v3

TIP = datetime(2026, 12, 2, 3, tzinfo=timezone.utc)
NOW = TIP - timedelta(hours=1)
DAY = (TIP - timedelta(hours=5)).date()


@pytest.fixture
def modules(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    return [
        importlib.import_module(f"scripts.{name}")
        for name in ("run_opportunity_rate_v3_pregame_shadow", "run_opportunity_rate_v3_shadow",
                     "collect_nba_pregame_lineups", "diagnose_opportunity_rate_v3_shadow")
    ]


def player(pid, starter, minutes, points):
    return {"athlete_id": pid, "starter": starter, "stats": {
        "minutes": minutes, "points": points, "rebounds": 4, "assists": 3,
        "threePointFieldGoalsMade-threePointFieldGoalsAttempted": "1-4",
    }}


def game(when, players):
    return {"date_utc": when.isoformat(), "retrieved_at": (when + timedelta(hours=2)).isoformat(),
            "season_type_id": 2, "status": "Final", "source": "ESPN", "players": players}


def season():
    return {
        str(day): game(TIP - timedelta(days=day), [
            player("1", False, 16, 8), player("2", True, 32, 23),
            *(player(f"p{i}", True, 30, 20 + i) for i in range(20)),
        ]) for day in range(1, 8)
    }


def project(market="PTS", games=None, history=None, **override):
    if history is None:
        history = [
            {"actual": 8, "opportunity": 16, "event_time": (TIP - timedelta(days=d)).isoformat()}
            for d in (5, 4, 3, 2, 1)
        ]
    return project_opportunity_rate_v3(
        market, history, history[-5:], games=season() if games is None else games,
        player_id="1", before_event_time=TIP.isoformat(), pooled_prior_efficiency=0.5,
        shrinkage_strength=10, **override,
    )


@pytest.mark.parametrize("market", ["PTS", "REB", "AST", "PRA", "3PM"])
def test_none_preserves_exact_output(market):
    before = project(market)
    after = project(market, pregame_expected_role=None, pregame_injury_status=None, role_confidence=None)
    assert json.dumps(after) == json.dumps(before)
    assert "is_role_flip" not in before["role_metadata"]


@pytest.mark.parametrize("override", [{"pregame_expected_role": "out"}, {"pregame_injury_status": "OUT"}])
def test_out_has_no_active_forecast(override):
    for market in ("PTS", "3PM"):
        result = project(market, **override)
        assert result["availability_status"] == "OUT"
        assert not result["ok"]
        assert "projected_value" not in result


def test_role_flip_weights_prior_and_personal_minutes():
    games = season()
    for i in (8, 9, 10):
        games[str(i)] = game(TIP - timedelta(days=i), [player("1", True, 36, 25)])
    normal = project(games=games, pregame_expected_role="bench")
    projected = project(games=games, pregame_expected_role="starter", role_confidence="projected_depth_chart")
    confirmed = project(games=games, pregame_expected_role="starter", role_confidence="confirmed_pregame")
    assert normal["projected_opportunity"] == 16
    assert projected["projected_opportunity"] == 26
    assert confirmed["projected_opportunity"] == 31
    assert projected["role_metadata"]["is_role_flip"]
    assert confirmed["role_metadata"]["prior_source"] == "starter_prior"
    assert confirmed["prior_efficiency"] > normal["prior_efficiency"]
    assert confirmed["projected_value"] > projected["projected_value"] > normal["projected_value"]


def test_established_starter_minutes_and_no_same_date_leakage():
    games = season()
    for sample in games.values():
        sample["players"][0]["starter"] = True
    starter = project(games=games, pregame_expected_role="starter", role_confidence="confirmed_pregame")
    assert starter["projected_opportunity"] == project(games=games)["projected_opportunity"] == 16
    assert not starter["role_metadata"]["is_role_flip"]
    demotion = project(games=games, pregame_expected_role="bench")
    assert demotion["role_metadata"]["is_role_flip"]
    assert demotion["projected_opportunity"] == 16  # No point-in-time bench baseline.
    clean = project(pregame_expected_role="starter", role_confidence="projected_depth_chart")
    assert clean["role_metadata"]["minutes_source"] == "league_target_role"
    history = [
        {"actual": 8, "opportunity": 16, "event_time": (TIP - timedelta(days=d)).isoformat()}
        for d in (5, 4, 3, 2, 1)
    ]
    games = season()
    for i, when in enumerate((TIP - timedelta(hours=1), TIP - timedelta(hours=4))):
        games[f"leaky-{i}"] = game(when, [player("1", True, 99, 99)])
        history.insert(0, {"actual": 99, "opportunity": 99, "event_time": when.isoformat()})
    assert project(games=games, history=history, pregame_expected_role="starter",
                   role_confidence="projected_depth_chart") == clean


@pytest.mark.parametrize("legacy_index", ["v3_shadow_daily_key", "v3_shadow_morning_key"])
def test_evening_revisions_grade_and_compare_without_overwriting_morning(
    tmp_path, modules, monkeypatch, legacy_index,
):
    runner, morning, collector, diagnostic = modules
    now = NOW
    monkeypatch.setattr(runner, "_utc_now", lambda: now)
    monkeypatch.setattr(forecast_archive, "_now", lambda: now)
    monkeypatch.setattr(runner, "_scheduled_events", lambda _: [("event", TIP, {"IND", "CHI"})])
    games_path = tmp_path / "nba" / "games.json"
    games_path.parent.mkdir()
    games = season()
    games_path.write_text(json.dumps({"games": games, "updated": (now - timedelta(minutes=30)).isoformat()}))
    archive, live, lineups = [tmp_path / f"{name}.sqlite" for name in ("shadow", "live", "lineups")]

    def snapshot(pid, path, version):
        return forecast_archive.archive_forecast({
            "sport": "nba", "event_id": "event", "event_start": TIP.isoformat(),
            "player_id": pid, "market": "PTS", "n_history": 7, "n_opportunity": 5,
            "projected_value": 9 if version == "opportunity-rate-v2" else 8,
            "projected_opportunity": 16, "source": "test",
            "model_version": version, "projection_at": now.isoformat(),
        }, path)

    for pid in ("1", "2"):
        assert snapshot(pid, archive, morning.MODEL_VERSION)["ok"]
        assert snapshot(pid, live, "opportunity-rate-v2")["ok"]
    predicate = "WHERE model_version = 'opportunity-rate-v3'" if legacy_index.endswith("morning_key") else ""
    with sqlite3.connect(archive) as conn:
        conn.execute(f"CREATE UNIQUE INDEX {legacy_index} "
                     f"ON forecast_snapshots (date(event_start), event_id, player_id, market) {predicate}")

    def morning_rows():
        with sqlite3.connect(archive) as conn:
            return json.dumps(conn.execute("""
                SELECT * FROM forecast_snapshots WHERE model_version = ? ORDER BY snapshot_id
            """, (morning.MODEL_VERSION,)).fetchall()).encode()

    original_morning = morning_rows()

    def lineup(captured, injury, confidence):
        return [collector.SnapshotRow(
            captured.isoformat(), DAY.isoformat(), "event", TIP.isoformat(), team, pid, name,
            status, "", role, confidence, "ESPN", True, captured.isoformat(),
        ) for team, pid, name, status, role in (
            ("IND", "1", "Spot Starter", "ACTIVE", "starter"),
            ("CHI", "2", "Veteran", injury, "starter"),
        )]

    collector.append_snapshots(lineups, lineup(now, "ACTIVE", "projected_depth_chart"))
    assert runner.generate(tmp_path, archive, lineups, DAY)[0][1] == 10
    assert morning_rows() == original_morning
    now += timedelta(minutes=1)
    assert runner.generate(tmp_path, archive, lineups, DAY) == []
    now += timedelta(minutes=20)
    collector.append_snapshots(lineups, lineup(now, "OUT", "confirmed_pregame"))
    assert runner.generate(tmp_path, archive, lineups, DAY)[0][1:] == (
        5, ["Spot Starter (bench → starter)"], ["Veteran"],
    )
    assert morning._save_snapshots(archive, [{
        "event_id": "event", "event_start": TIP.isoformat(), "player_id": "1", "market": "PTS",
    }])["duplicates"] == 1
    latest_capture = now.isoformat()
    now += timedelta(minutes=1)
    assert runner.generate(tmp_path, archive, lineups, DAY) == []
    assert morning_rows() == original_morning

    packed = gzip.compress(archive.read_bytes())
    archive.write_bytes(gzip.decompress(packed))
    with sqlite3.connect(archive) as conn:
        assert dict(conn.execute("SELECT model_version, COUNT(*) FROM forecast_snapshots GROUP BY 1")) == {
            morning.MODEL_VERSION: 2, PREGAME_MODEL_VERSION: 15,
        }
        assert conn.execute("""
            SELECT COUNT(*) FROM forecast_snapshots WHERE player_id = '2'
            AND json_extract(payload_json, '$.lineup_captured_at') = ?
        """, (latest_capture,)).fetchone()[0] == 0
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(forecast_snapshots)")}
        assert "v3_shadow_revision_key" in indexes
        assert legacy_index not in indexes
        # Bypass the runner and the observation key, as a separate writer could.
        columns = [row[1] for row in conn.execute("PRAGMA table_info(forecast_snapshots)")
                   if row[1] not in {"snapshot_id", "observation_key"}]
        for model in (morning.MODEL_VERSION, PREGAME_MODEL_VERSION):
            with pytest.raises(sqlite3.IntegrityError, match="v3_shadow_revision_key"):
                conn.execute(f"""
                    INSERT INTO forecast_snapshots (snapshot_id, observation_key, {', '.join(columns)})
                    SELECT 'duplicate', 'distinct-observation-key', {', '.join(columns)}
                    FROM forecast_snapshots WHERE model_version = ? LIMIT 1
                """, (model,))
        old, latest = [row[0] for row in conn.execute("""
            SELECT projected_value FROM forecast_snapshots
            WHERE model_version = ? AND player_id = '1' AND market = 'PTS'
            ORDER BY projection_at
        """, (PREGAME_MODEL_VERSION,))]
        assert old != latest
    now = TIP + timedelta(hours=3)
    assert runner.generate(tmp_path, archive, lineups, DAY) == []
    games["event"] = game(TIP, [player("1", True, 32, 24), player("2", True, 30, 20)])
    games_path.write_text(json.dumps({"games": games}))

    grade_module = importlib.import_module("scripts.grade_forecast_archive")

    class Clock(datetime):
        @classmethod
        def now(cls, _tz):
            return now

    monkeypatch.setattr(grade_module, "datetime", Clock)
    assert runner.grade(archive, tmp_path)["graded"] == 17
    assert runner.grade(archive, tmp_path)["graded"] == 0
    assert runner.grade(live, tmp_path)["graded"] == 2
    assert morning_rows() == original_morning
    report = diagnostic.render(live, archive, games_path)
    assert "Three-way comparison" in report
    assert "OUT exclusions in latest lineup revisions:** 1" in report
    assert "### Role Flip" in report and "### Spot Starter" in report
    paired, three_way = report.split("## Three-way comparison")
    assert "| PTS | 2 |" in paired.split("### Starter")[0]
    overall = three_way.split("### Starter")[0]
    point_rows = [line for line in overall.splitlines() if line.startswith("| PTS |")]
    expected = f"15.00 → 16.00 → {24 - latest:.2f}"
    assert point_rows == [f"| PTS | 1 | {expected} | {expected} | {expected} | 16.00 → 16.00 → 5.43 (1) |"]


def test_evening_refresh_uses_same_sweep_when_second_scoreboard_call_fails(
    tmp_path, modules, monkeypatch,
):
    runner, morning, collector, _ = modules
    v4 = importlib.import_module("scripts.run_opportunity_rate_v4_shadow")
    now = NOW
    for module, name in ((runner, "_utc_now"), (v4, "_utc_now"), (forecast_archive, "_now")):
        monkeypatch.setattr(module, name, lambda: now)
    monkeypatch.setattr(runner, "sleep", lambda _: None)
    requests = []

    def unavailable(url):
        requests.append(url)
        raise TimeoutError("ESPN timed out after collector validated the slate")

    monkeypatch.setattr(runner, "fetch_json", unavailable)
    nba = tmp_path / "nba"
    nba.mkdir()
    (nba / "games.json").write_text(json.dumps({"games": season()}))
    history, lineups, shadow = (tmp_path / file for file in ("v3.sqlite", "lineups.sqlite", "v4.sqlite"))
    capture_id = "current-attempt"
    captured_at = NOW - timedelta(minutes=2)
    # Only one team returned usable live data. A player's current injury
    # status is known without pretending to know their expected role.
    collector.append_snapshots(lineups, [
        collector.SnapshotRow(captured_at.isoformat(), DAY.isoformat(), "event", TIP.isoformat(),
                              "IND", "1", "One", "QUESTIONABLE", "", "unknown", "injury_only",
                              "ESPN", True, captured_at.isoformat()),
        collector.SnapshotRow(captured_at.isoformat(), DAY.isoformat(), "event", TIP.isoformat(),
                              "IND", "2", "Two", "OUT", "", "out", "injury_only",
                              "ESPN", True, captured_at.isoformat()),
    ], capture_id=capture_id, schedule=[
        ("event", DAY.isoformat(), captured_at.isoformat(), TIP.isoformat(), "IND", "CHI"),
    ])
    with pytest.raises(RuntimeError, match="revalidate"):
        runner.generate(tmp_path, history, lineups, DAY, capture_id="different-attempt")
    assert not history.exists()
    assert runner.generate(tmp_path, history, lineups, DAY, capture_id=capture_id) == [
        ("CHI / IND", 5, [], ["Two"]),
    ]
    assert len(requests) == 6
    with sqlite3.connect(history) as conn:
        rows = conn.execute("""
            SELECT model_version, player_id, json_extract(payload_json, '$.lineup_captured_at'),
                   json_extract(payload_json, '$.role_metadata.is_role_flip'),
                   json_extract(payload_json, '$.role_metadata.pregame_availability_status')
            FROM forecast_snapshots
        """).fetchall()
        assert rows == [(PREGAME_MODEL_VERSION, "1", captured_at.isoformat(), 0, "QUESTIONABLE")] * 5
    assert v4.generate(tmp_path, shadow, history, lineups, DAY) == {"event": 4}
    with sqlite3.connect(shadow) as conn:
        assert conn.execute("""
            SELECT DISTINCT player_id, json_extract(payload_json, '$.lineup_captured_at')
            FROM forecast_snapshots
        """).fetchall() == [("1", captured_at.isoformat())]

    now += timedelta(minutes=16)
    with pytest.raises(RuntimeError, match="revalidate"):
        runner.generate(tmp_path, history, lineups, DAY, capture_id=capture_id)

    # A fresh successful ESPN response with no eligible games is not an outage.
    now = NOW
    monkeypatch.setattr(runner, "fetch_json", lambda _: {"events": []})
    assert runner.generate(tmp_path, tmp_path / "unused.sqlite", lineups, DAY, capture_id=capture_id) == []
