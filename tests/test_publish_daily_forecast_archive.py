"""Exercise the real daily publisher against competing Git writers."""
import gzip
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

from betting_model import forecast_archive as player
from betting_model import game_outcomes_archive as game
from scripts.merge_forecast_archives import merge_archives


PLAYER = Path("forecasts/forecast_archive.sqlite.gz")
GAME = Path("forecasts/game_outcomes.sqlite.gz")


def game_row(event, stamp, *, sport="nba"):
    return dict(
        sport=sport, event_id=event, home_team="BOS", away_team="NYK",
        scheduled_start_utc="2026-12-31T23:00:00Z",
        projected_home_score=110, projected_away_score=105,
        projected_margin=5, fair_home_spread=-5, projected_total=215,
        home_win_prob=.6, away_win_prob=.4, fair_home_ml=-150, fair_away_ml=150,
        forecast_timestamp=stamp, input_cutoff_timestamp=stamp, source="fixture",
    )


def player_row(pid, stamp):
    return dict(
        sport="nba", event_id="1", player_id=pid, market="PTS",
        event_start="2026-12-31T23:00:00Z", projected_value=10,
        model_version="opportunity-rate-v2", projection_at=stamp, source="test",
        n_history=5, n_opportunity=5,
    )


def add_game_result(db, event, score, stamp, supersedes=None):
    result = game.attach_game_result(dict(
        sport="nba", event_id=event, status="final", result_source="fixture",
        retrieved_at=stamp, actual_home_score=score, actual_away_score=90,
        home_team="BOS", away_team="NYK", supersedes_result_id=supersedes,
    ), db)
    assert result["ok"], result
    return result["result_id"]


def zipped(db, gz):
    gz.parent.mkdir(parents=True, exist_ok=True)
    gz.write_bytes(gzip.compress(db.read_bytes(), mtime=0))


def unpack(gz, db):
    db.write_bytes(gzip.decompress(gz.read_bytes()))
    return db


def rows(db, table):
    with sqlite3.connect(db) as conn:
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return set(conn.execute(f"SELECT * FROM {table}"))


STAMP = "2026-12-31T18:00:00Z"
NEXT = "2026-12-31T20:07:00Z"
LATER = "2026-12-31T20:08:00Z"


@pytest.mark.skipif(os.name != "posix" or not shutil.which("git") or not shutil.which("bash"),
                    reason="publisher requires Bash and Git")
@pytest.mark.parametrize("scenario", ["game-only", "both", "unexpected", "ambiguous-game"])
def test_daily_publisher_reconciles_concurrent_archives(tmp_path, scenario):
    project = Path(__file__).resolve().parents[1]
    remote, daily, pregame = (tmp_path / name for name in ("remote.git", "daily", "pregame"))

    def git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True,
                              capture_output=True, text=True).stdout.strip()

    git(tmp_path, "init", "--bare", str(remote))
    git(tmp_path, "init", "-b", "historical-data", str(daily))
    git(daily, "remote", "add", "origin", str(remote))
    def commit(cwd, title):
        git(cwd, "add", "-A")
        git(cwd, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-m", title)

    base_game, base_player = tmp_path / "game-base.db", tmp_path / "player-base.db"
    assert game.archive_forecast(game_row("1", STAMP), base_game)["ok"]
    prior_id = add_game_result(base_game, "old", 100, STAMP)
    assert player.archive_forecast(player_row("1", STAMP), base_player)["ok"]
    zipped(base_game, daily / GAME)
    zipped(base_player, daily / PLAYER)
    (daily / "shared.txt").write_text("base\n")
    commit(daily, "base")
    git(daily, "push", "origin", "historical-data")
    git(tmp_path, "clone", "-b", "historical-data", str(remote), str(pregame))

    # The successful pregame run lands its game-line forecasts first, just as
    # run #112 did before daily run #86 attempted publication.
    up_game = unpack(pregame / GAME, tmp_path / "game-up.db")
    assert game.archive_forecast(game_row("2", NEXT), up_game)["ok"]
    zipped(up_game, pregame / GAME)
    up_player = unpack(pregame / PLAYER, tmp_path / "player-up.db")
    if scenario == "both":
        assert player.archive_forecast(player_row("2", NEXT), up_player)["ok"]
        zipped(up_player, pregame / PLAYER)
    (pregame / "pregame-report.md").write_text("fresh pregame")
    if scenario == "unexpected":
        (pregame / "shared.txt").write_text("pregame change\n")
    commit(pregame, "pregame publish")
    git(pregame, "push", "origin", "historical-data")
    winner = git(pregame, "rev-parse", "HEAD")

    in_game = unpack(daily / GAME, tmp_path / "game-in.db")
    event, timestamp = ("2", NEXT) if scenario == "ambiguous-game" else ("3", LATER)
    assert game.archive_forecast(game_row(event, timestamp), in_game)["ok"]
    add_game_result(in_game, "old", 101, LATER, supersedes=prior_id)
    zipped(in_game, daily / GAME)
    in_player = unpack(daily / PLAYER, tmp_path / "player-in.db")
    assert player.archive_forecast(player_row("3", LATER), in_player)["ok"]
    zipped(in_player, daily / PLAYER)
    (daily / "daily-report.json").write_text('{"generated": true}')
    if scenario == "unexpected":
        (daily / "shared.txt").write_text("daily change\n")
    # Avoid the workflow's retry sleep in fixture runs, use real Python/Git.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sleep").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "sleep").chmod(0o755)
    (bin_dir / "python").symlink_to(sys.executable)
    env = {**os.environ, "RUN_ID": "fixture", "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    run = subprocess.run(["bash", "scripts/publish_daily_forecast_archive.sh", str(daily)],
                         cwd=project, env=env, capture_output=True, text=True, timeout=30)
    git(pregame, "fetch", "origin", "historical-data")
    if scenario in {"unexpected", "ambiguous-game"}:
        assert run.returncode != 0
        assert git(pregame, "rev-parse", "FETCH_HEAD") == winner
        assert "Could not safely reconcile" in run.stdout
        assert not (daily / ".git/rebase-merge").exists()
        return

    assert run.returncode == 0, run.stdout + run.stderr
    assert git(pregame, "rev-parse", "FETCH_HEAD") == git(daily, "rev-parse", "HEAD")
    assert "Reconciling concurrent game forecast archive" in run.stdout
    if scenario == "both":
        assert "Reconciling concurrent player forecast archive" in run.stdout
    for archive_path, left, right, tables in (
        (GAME, up_game, in_game, ("game_forecasts", "game_results")),
        (PLAYER, up_player, in_player, ("forecast_snapshots", "forecast_results")),
    ):
        merged = unpack(daily / archive_path, tmp_path / f"{archive_path.name}.db")
        for table in tables:
            assert rows(merged, table) == rows(left, table) | rows(right, table)
    assert (daily / "pregame-report.md").read_text() == "fresh pregame"
    assert (daily / "daily-report.json").read_text() == '{"generated": true}'
    assert git(daily, "status", "--porcelain") == ""


def test_game_merge_rejects_independent_final_results(tmp_path):
    base, left, right = (tmp_path / name for name in ("base.db", "left.db", "right.db"))
    assert game.archive_forecast(game_row("1", STAMP), base)["ok"]
    shutil.copyfile(base, left)
    shutil.copyfile(base, right)
    add_game_result(left, "1", 100, NEXT)
    add_game_result(right, "1", 101, LATER)
    a, b, output = (tmp_path / name for name in ("left.gz", "right.gz", "output.gz"))
    zipped(left, a)
    zipped(right, b)
    output.write_bytes(b"unchanged")
    with pytest.raises(ValueError, match="conflicting unsuperseded"):
        merge_archives(a, b, output, archive_kind="game")
    assert output.read_bytes() == b"unchanged"
