"""Resolve only append-only SQLite forecast archive conflicts, without losing rows."""
from __future__ import annotations
import argparse
import gzip
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path


def merge_archives(upstream: Path, incoming: Path, output: Path) -> None:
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
            if db.execute("""
                SELECT key, value FROM main.forecast_meta
                EXCEPT SELECT key, value FROM incoming.forecast_meta
            """).fetchone() or db.execute("""
                SELECT key, value FROM incoming.forecast_meta
                EXCEPT SELECT key, value FROM main.forecast_meta
            """).fetchone():
                raise ValueError("forecast archive metadata differs")
            for table, identity in (("forecast_snapshots", "snapshot_id"), ("forecast_results", "result_id")):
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
                # No OR IGNORE: an observation_key collision with a different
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
            if db.execute("""
                SELECT snapshot_id FROM forecast_results r
                WHERE NOT EXISTS (
                    SELECT 1 FROM forecast_results newer
                    WHERE newer.supersedes_result_id = r.result_id
                )
                GROUP BY snapshot_id HAVING COUNT(*) > 1 LIMIT 1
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
    args = parser.parse_args()
    merge_archives(args.upstream, args.incoming, args.output)


if __name__ == "__main__":
    main()
