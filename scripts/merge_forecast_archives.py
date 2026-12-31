"""Reconcile append-only player and game forecast archives without losing rows."""
from __future__ import annotations
import argparse
import gzip
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path


def merge_archives(upstream: Path, incoming: Path, output: Path, *, archive_kind: str = "player") -> None:
    if archive_kind == "player":
        meta = "forecast_meta"
        tables = (("forecast_snapshots", "snapshot_id"), ("forecast_results", "result_id"))
        results = "forecast_results"
        result_key = ("snapshot_id",)
    elif archive_kind == "game":
        meta = "game_meta"
        tables = (("game_forecasts", "forecast_id"), ("game_results", "result_id"))
        results = "game_results"
        result_key = ("sport", "event_id")
    else:
        raise ValueError(f"unknown archive kind: {archive_kind}")
    # A failed merge never replaces the existing compressed archive.
    with tempfile.TemporaryDirectory(prefix="edge-archive-merge-") as work:
        root = Path(work)
        left, right = root / "upstream.sqlite", root / "incoming.sqlite"
        for archive, database in ((upstream, left), (incoming, right)):
            with gzip.open(archive, "rb") as source, database.open("wb") as target:
                shutil.copyfileobj(source, target)
        db = sqlite3.connect(left, uri=True)
        try:
            db.execute("ATTACH DATABASE ? AS incoming", (right.as_uri() + "?mode=ro",))
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            db.execute("PRAGMA defer_foreign_keys=ON")
            if db.execute(f"""
                SELECT key, value FROM main.{meta}
                EXCEPT SELECT key, value FROM incoming.{meta}
            """).fetchone() or db.execute(f"""
                SELECT key, value FROM incoming.{meta}
                EXCEPT SELECT key, value FROM main.{meta}
            """).fetchone():
                raise ValueError("forecast archive metadata differs")
            for table, identity in tables:
                columns = [row[1] for row in db.execute(f"PRAGMA main.table_info({table})")]
                incoming_columns = [row[1] for row in db.execute(f"PRAGMA incoming.table_info({table})")]
                if not columns or columns != incoming_columns:
                    raise ValueError(f"{table} schema differs")
                fields = ", ".join('"' + column + '"' for column in columns)
                equal = " AND ".join(f'l."{column}" IS r."{column}"' for column in columns)
                conflict = db.execute(f"""
                    SELECT 1 FROM main.{table} l JOIN incoming.{table} r USING ({identity})
                    WHERE NOT ({equal}) LIMIT 1
                """).fetchone()
                if conflict:
                    raise ValueError(f"immutable {table} row differs")
                # No OR IGNORE: a natural-key collision with a different
                # immutable ID must fail rather than silently drop forecasts.
                db.execute(f"""
                    INSERT INTO main.{table} ({fields})
                    SELECT {fields} FROM incoming.{table} r
                    WHERE NOT EXISTS (
                        SELECT 1 FROM main.{table} l WHERE l.{identity} = r.{identity}
                    )
                """)
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("forecast archive foreign key check failed")
            key_fields = ", ".join(f'r."{name}"' for name in result_key)
            same_key = " AND ".join(f'r."{name}" IS p."{name}"' for name in result_key)
            if db.execute(f"""
                SELECT 1 FROM {results} r JOIN {results} p
                ON r.supersedes_result_id = p.result_id
                WHERE NOT ({same_key}) LIMIT 1
            """).fetchone():
                raise ValueError("correction refers to a different forecast or game")
            if db.execute(f"""
                SELECT {key_fields} FROM {results} r
                WHERE NOT EXISTS (
                    SELECT 1 FROM {results} newer
                    WHERE newer.supersedes_result_id = r.result_id
                )
                GROUP BY {key_fields} HAVING COUNT(*) > 1 LIMIT 1
            """).fetchone():
                raise ValueError("conflicting unsuperseded forecast results")
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
        output.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".forecast-merge-", dir=output.parent)
        try:
            with os.fdopen(fd, "wb") as raw, gzip.GzipFile(fileobj=raw, filename="", mode="wb", mtime=0) as zipped, left.open("rb") as source:
                shutil.copyfileobj(source, zipped)
            os.replace(temporary, output)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("upstream", type=Path)
    parser.add_argument("incoming", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--archive-kind", choices=("player", "game"), default="player")
    args = parser.parse_args()
    merge_archives(args.upstream, args.incoming, args.output, archive_kind=args.archive_kind)


if __name__ == "__main__":
    main()
