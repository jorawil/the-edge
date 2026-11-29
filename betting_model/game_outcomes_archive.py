"""Isolated append-only archive for game-level forecasts and final outcomes.

This module deliberately does not import or modify the player-prop archive.
"""
from __future__ import annotations

import json
import math
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
MODEL_VERSION = "game-outcomes-v1"


def _aware(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a timezone-aware ISO timestamp")
    raw = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{label} must be a timezone-aware ISO timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must be a timezone-aware ISO timestamp")
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _number(value: Any, label: str, *, minimum: float | None = None,
            maximum: float | None = None) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{label} must be finite")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} must be finite") from exc
    if not math.isfinite(result):
        raise ValueError(f"{label} must be finite")
    if minimum is not None and result < minimum:
        raise ValueError(f"{label} must be >= {minimum}")
    if maximum is not None and result > maximum:
        raise ValueError(f"{label} must be <= {maximum}")
    return result


def connect(path: Path) -> sqlite3.Connection:
    """Open the separate game-outcomes database and ensure its schema."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS game_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS game_forecasts (
        forecast_id TEXT PRIMARY KEY,
        sport TEXT NOT NULL,
        event_id TEXT NOT NULL,
        home_team TEXT NOT NULL,
        away_team TEXT NOT NULL,
        scheduled_start_utc TEXT NOT NULL,
        projected_home_score REAL NOT NULL,
        projected_away_score REAL NOT NULL,
        projected_margin REAL NOT NULL,
        fair_home_spread REAL NOT NULL,
        projected_total REAL NOT NULL,
        home_win_prob REAL NOT NULL,
        away_win_prob REAL NOT NULL,
        fair_home_ml INTEGER NOT NULL,
        fair_away_ml INTEGER NOT NULL,
        model_version TEXT NOT NULL,
        forecast_timestamp TEXT NOT NULL,
        input_cutoff_timestamp TEXT NOT NULL,
        source TEXT NOT NULL,
        warnings TEXT NOT NULL,
        market_home_spread REAL,
        market_total REAL,
        market_home_ml INTEGER,
        market_away_ml INTEGER,
        payload_json TEXT NOT NULL,
        UNIQUE(sport,event_id,forecast_timestamp,model_version)
    );
    CREATE TABLE IF NOT EXISTS game_results (
        result_id TEXT PRIMARY KEY,
        sport TEXT NOT NULL,
        event_id TEXT NOT NULL,
        actual_home_score REAL,
        actual_away_score REAL,
        actual_margin REAL,
        actual_total REAL,
        winning_team TEXT,
        status TEXT NOT NULL,
        result_source TEXT NOT NULL,
        retrieved_at TEXT NOT NULL,
        supersedes_result_id TEXT,
        FOREIGN KEY(supersedes_result_id) REFERENCES game_results(result_id)
    );
    CREATE INDEX IF NOT EXISTS idx_game_forecasts_event
        ON game_forecasts(sport,event_id,forecast_timestamp);
    CREATE INDEX IF NOT EXISTS idx_game_results_event
        ON game_results(sport,event_id,retrieved_at);
    CREATE TRIGGER IF NOT EXISTS game_forecasts_no_update
    BEFORE UPDATE ON game_forecasts BEGIN
        SELECT RAISE(ABORT,'game forecasts are immutable');
    END;
    CREATE TRIGGER IF NOT EXISTS game_forecasts_no_delete
    BEFORE DELETE ON game_forecasts BEGIN
        SELECT RAISE(ABORT,'game forecasts are immutable');
    END;
    CREATE TRIGGER IF NOT EXISTS game_results_no_update
    BEFORE UPDATE ON game_results BEGIN
        SELECT RAISE(ABORT,'game results are immutable');
    END;
    CREATE TRIGGER IF NOT EXISTS game_results_no_delete
    BEFORE DELETE ON game_results BEGIN
        SELECT RAISE(ABORT,'game results are immutable');
    END;
    """)
    conn.execute(
        "INSERT INTO game_meta(key,value) VALUES('schema_version',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(SCHEMA_VERSION),),
    )
    conn.execute(
        "INSERT INTO game_meta(key,value) VALUES('archive_name','game-outcomes-v1') "
        "ON CONFLICT(key) DO NOTHING"
    )
    conn.commit()
    return SCHEMA_VERSION


def archive_forecast(row: dict[str, Any], path: Path) -> dict[str, Any]:
    required = (
        "sport", "event_id", "home_team", "away_team", "scheduled_start_utc",
        "projected_home_score", "projected_away_score", "projected_margin",
        "fair_home_spread", "projected_total", "home_win_prob", "away_win_prob",
        "fair_home_ml", "fair_away_ml", "forecast_timestamp",
        "input_cutoff_timestamp", "source",
    )
    missing = [key for key in required if row.get(key) in (None, "")]
    if missing:
        return {"ok": False, "reason": "missing required fields", "fields": missing}
    try:
        start = _aware(row["scheduled_start_utc"], "scheduled_start_utc")
        forecast_at = _aware(row["forecast_timestamp"], "forecast_timestamp")
        cutoff = _aware(row["input_cutoff_timestamp"], "input_cutoff_timestamp")
        if cutoff > forecast_at:
            raise ValueError("input cutoff cannot be after forecast timestamp")
        if forecast_at >= start:
            raise ValueError("forecast must precede scheduled start")
        numeric = {
            key: _number(row[key], key)
            for key in ("projected_home_score", "projected_away_score",
                        "projected_margin", "fair_home_spread", "projected_total")
        }
        home_prob = _number(row["home_win_prob"], "home_win_prob", minimum=0, maximum=1)
        away_prob = _number(row["away_win_prob"], "away_win_prob", minimum=0, maximum=1)
        if abs(home_prob + away_prob - 1.0) > 1e-6:
            raise ValueError("home_win_prob and away_win_prob must sum to 1")
        home_ml = int(row["fair_home_ml"])
        away_ml = int(row["fair_away_ml"])
        sport = str(row["sport"]).strip().lower()
        event_id = str(row["event_id"]).strip()
        home = str(row["home_team"]).strip()
        away = str(row["away_team"]).strip()
        source = str(row["source"]).strip()
        version = str(row.get("model_version") or MODEL_VERSION)
        if sport not in {"nba", "nfl"} or not all((event_id, home, away, source)):
            raise ValueError("sport must be nba/nfl and identity/source fields must be nonblank")
        if version != MODEL_VERSION:
            raise ValueError(f"model_version must be {MODEL_VERSION}")
        market_spread = row.get("market_home_spread")
        market_total = row.get("market_total")
        market_home_ml = row.get("market_home_ml")
        market_away_ml = row.get("market_away_ml")
        for key, value in (("market_home_spread", market_spread), ("market_total", market_total)):
            if value is not None:
                _number(value, key)
        warnings = row.get("warnings") or []
        if not isinstance(warnings, list):
            raise ValueError("warnings must be a list")
    except (ValueError, TypeError, OverflowError) as exc:
        return {"ok": False, "reason": str(exc)}

    forecast_id = str(uuid.uuid4())
    values = (
        forecast_id, sport, event_id, home, away, start,
        numeric["projected_home_score"], numeric["projected_away_score"],
        numeric["projected_margin"], numeric["fair_home_spread"],
        numeric["projected_total"], home_prob, away_prob, home_ml, away_ml,
        version, forecast_at, cutoff, source, json.dumps(warnings, sort_keys=True),
        market_spread, market_total, market_home_ml, market_away_ml,
        json.dumps(row, sort_keys=True, default=str),
    )
    with connect(path) as conn:
        try:
            conn.execute("""INSERT INTO game_forecasts(
                forecast_id,sport,event_id,home_team,away_team,scheduled_start_utc,
                projected_home_score,projected_away_score,projected_margin,
                fair_home_spread,projected_total,home_win_prob,away_win_prob,
                fair_home_ml,fair_away_ml,model_version,forecast_timestamp,
                input_cutoff_timestamp,source,warnings,market_home_spread,
                market_total,market_home_ml,market_away_ml,payload_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", values)
        except sqlite3.IntegrityError as exc:
            return {"ok": False, "reason": f"duplicate or invalid forecast: {exc}"}
    return {"ok": True, "forecast_id": forecast_id}


def attach_game_result(row: dict[str, Any], path: Path) -> dict[str, Any]:
    required = ("sport", "event_id", "status", "result_source", "retrieved_at")
    missing = [key for key in required if row.get(key) in (None, "")]
    if missing:
        return {"ok": False, "reason": "missing required fields", "fields": missing}
    try:
        retrieved = _aware(row["retrieved_at"], "retrieved_at")
        sport = str(row["sport"]).strip().lower()
        event_id = str(row["event_id"]).strip()
        status = str(row["status"]).strip().lower()
        source = str(row["result_source"]).strip()
        if sport not in {"nba", "nfl"} or not event_id or not source:
            raise ValueError("sport/event_id/result_source is invalid")
        if status not in {"final", "postponed", "cancelled", "suspended"}:
            raise ValueError("unsupported game result status")
        scores = (row.get("actual_home_score"), row.get("actual_away_score"))
        if status == "final" and any(value is None for value in scores):
            raise ValueError("final results require both actual scores")
        if status != "final" and any(value is not None for value in scores):
            raise ValueError("non-final results cannot contain actual scores")
        home_score = None if scores[0] is None else _number(scores[0], "actual_home_score", minimum=0)
        away_score = None if scores[1] is None else _number(scores[1], "actual_away_score", minimum=0)
        margin = None if home_score is None else home_score - away_score
        total = None if home_score is None else home_score + away_score
        winner = row.get("winning_team")
        if status == "final":
            winner = winner or (row.get("home_team") if margin > 0 else row.get("away_team") if margin < 0 else "tie")
        supersedes = row.get("supersedes_result_id")
    except (ValueError, TypeError) as exc:
        return {"ok": False, "reason": str(exc)}

    result_id = str(uuid.uuid4())
    with connect(path) as conn:
        active = conn.execute(
            """SELECT result_id FROM game_results WHERE sport=? AND event_id=?
               AND NOT EXISTS (SELECT 1 FROM game_results newer
                               WHERE newer.supersedes_result_id=game_results.result_id)""",
            (sport, event_id),
        ).fetchall()
        if active and not supersedes:
            return {"ok": False, "reason": "result exists; corrections must supersede the active result"}
        if supersedes:
            prior = conn.execute(
                "SELECT sport,event_id FROM game_results WHERE result_id=?", (supersedes,)
            ).fetchone()
            if prior is None or (prior["sport"], prior["event_id"]) != (sport, event_id):
                return {"ok": False, "reason": "superseded result must belong to this game"}
            if conn.execute("SELECT 1 FROM game_results WHERE supersedes_result_id=?", (supersedes,)).fetchone():
                return {"ok": False, "reason": "result has already been superseded"}
        conn.execute("""INSERT INTO game_results(
            result_id,sport,event_id,actual_home_score,actual_away_score,
            actual_margin,actual_total,winning_team,status,result_source,
            retrieved_at,supersedes_result_id
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (result_id, sport, event_id, home_score, away_score, margin, total,
         winner, status, source, retrieved, supersedes))
    return {"ok": True, "result_id": result_id}
