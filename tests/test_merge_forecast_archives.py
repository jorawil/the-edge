from datetime import datetime, timezone
import gzip
import shutil
import sqlite3

import pytest

from betting_model import forecast_archive as archive
from scripts.merge_forecast_archives import merge_archives


def _zip(db, path):
    with db.open("rb") as source, gzip.open(path, "wb") as target:
        shutil.copyfileobj(source, target)


def _row(pid, event, start, stamp, sport):
    return dict(sport=sport, event_id=event, event_start=start, player_id=pid,
                market="PTS" if sport == "nba" else "RUSH_YDS", projected_value=10,
                model_version="opportunity-rate-v2", projection_at=stamp,
                source="test", n_history=5, n_opportunity=5)


def test_daily_and_pregame_archive_conflict_preserves_both_snapshots_and_grade(tmp_path, monkeypatch):
    base, upstream, incoming = [tmp_path / name for name in ("base.db", "up.db", "in.db")]
    before = datetime(2026, 12, 21, 17, tzinfo=timezone.utc)
    monkeypatch.setattr(archive, "_now", lambda: before)
    original = archive.archive_forecast(
        _row("1", "nba", "2026-12-21T18:00:00Z", before.isoformat(), "nba"), base
    )["snapshot_id"]
    shutil.copyfile(base, upstream)
    shutil.copyfile(base, incoming)
    assert archive.archive_forecast(
        _row("2", "nfl", "2026-12-22T01:15:00Z", before.isoformat(), "nfl"), upstream
    )["ok"]
    after = datetime(2026, 12, 21, 23, tzinfo=timezone.utc)
    monkeypatch.setattr(archive, "_now", lambda: after)
    assert archive.attach_forecast_result(original, actual_stat=11, game_status="final",
                                           result_source="test", retrieved_at=after.isoformat(),
                                           path=incoming)["ok"]
    assert archive.archive_forecast(
        _row("3", "nfl", "2026-12-22T01:15:00Z", after.isoformat(), "nfl"), incoming
    )["ok"]
    a, b, out = [tmp_path / name for name in ("up.gz", "in.gz", "merged.gz")]
    _zip(upstream, a)
    _zip(incoming, b)
    merge_archives(a, b, out)
    path = tmp_path / "merged.db"
    path.write_bytes(gzip.decompress(out.read_bytes()))
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT player_id FROM forecast_snapshots ORDER BY player_id").fetchall() == [("1",), ("2",), ("3",)]
        assert db.execute("SELECT snapshot_id, actual_stat FROM forecast_results").fetchall() == [(original, 11)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_merge_rejects_ambiguous_observation_key_without_replacing_output(tmp_path, monkeypatch):
    before = datetime(2026, 12, 21, 17, tzinfo=timezone.utc)
    monkeypatch.setattr(archive, "_now", lambda: before)
    row = _row("1", "nfl", "2026-12-22T01:15:00Z", before.isoformat(), "nfl")
    a, b, out = [tmp_path / name for name in ("up.gz", "in.gz", "merged.gz")]
    for i, path in enumerate((a, b)):
        db = tmp_path / f"{i}.db"
        assert archive.archive_forecast(row, db)["ok"]
        _zip(db, path)
    out.write_bytes(b"unchanged")
    with pytest.raises(sqlite3.IntegrityError):
        merge_archives(a, b, out)
    assert out.read_bytes() == b"unchanged"
