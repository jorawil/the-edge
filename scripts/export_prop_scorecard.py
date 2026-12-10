"""Export a read-only, 14-day accuracy scorecard for props and game lines."""
from __future__ import annotations

import argparse
import gzip
import json
import math
import shutil
import sqlite3
import tempfile
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

if __package__:
    from .collect_espn_game_lines import load_market_lines
    from .game_line_grading import game_line_scorecard
else:
    from collect_espn_game_lines import load_market_lines
    from game_line_grading import game_line_scorecard


EASTERN = ZoneInfo("America/New_York")
WINDOW_DAYS = 14
V2 = "opportunity-rate-v2"
V3 = "opportunity-rate-v3-pregame"
V4 = "opportunity-rate-v4"
ARCHIVES = (
    ("forecast_archive.sqlite.gz", V2),
    ("opportunity_rate_v3_shadow.sqlite.gz", V3),
    ("opportunity_rate_v4_shadow.sqlite.gz", V4),
)
NBA_MARKETS = ("PRA", "REB", "AST", "PTS")
NFL_MARKETS = ("RUSH+REC", "RUSH_YDS", "REC_YDS", "PASS_YDS")
NBA_MODELS = (("v2", V2), ("v3-pregame", V3), ("v4 shadow", V4))
# Daily v2 calculates the two legs consecutively, but doesn't store a run ID.
# Require the same forecast-input timestamp and near-simultaneous projections.
COMBINATION_MAX_SKEW = timedelta(seconds=1)


@dataclass(frozen=True)
class Sample:
    projected: float
    actual: float
    line: float | None


def _time(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (AttributeError, TypeError, ValueError):
        return None


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _archived_line(payload: str) -> float | None:
    """Use a documented sportsbook line, never a projection or implied line."""
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("book"), str) or not data["book"].strip():
        return None
    line = _number(data.get("line"))
    return line if line is not None and line >= 0 else None


def _rows(path, first, end, as_of):
    if not path.exists():
        return
    with tempfile.TemporaryDirectory(prefix="edge-scorecard-") as tmp:
        sqlite_path = Path(tmp) / "forecasts.sqlite"
        with gzip.open(path, "rb") as source, sqlite_path.open("wb") as target:
            shutil.copyfileobj(source, target)
        with closing(sqlite3.connect(sqlite_path.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            yield from conn.execute("""
                SELECT s.snapshot_id,s.sport,s.event_id,s.event_start,s.player_id,s.team,
                       s.market,s.model_version,s.projected_value,s.projection_at,
                       s.projection_input_at,s.archived_at,s.payload_json,r.actual_stat
                FROM forecast_snapshots s
                JOIN forecast_results r ON r.snapshot_id=s.snapshot_id
                WHERE julianday(s.event_start) >= julianday(:first)
                  AND julianday(s.event_start) < julianday(:end)
                  AND julianday(s.projection_at) < julianday(s.event_start)
                  AND julianday(s.archived_at) < julianday(s.event_start)
                  AND (s.projection_input_at IS NULL OR
                       julianday(s.projection_input_at) <= julianday(s.projection_at))
                  AND r.game_status='final' AND r.settlement='graded'
                  AND r.actual_stat IS NOT NULL
                  AND julianday(r.retrieved_at) > julianday(s.event_start)
                  AND julianday(r.retrieved_at) <= julianday(:as_of)
                  AND julianday(r.attached_at) <= julianday(:as_of)
                  AND r.result_id NOT IN (
                      SELECT newer.supersedes_result_id FROM forecast_results newer
                      WHERE newer.supersedes_result_id IS NOT NULL
                        AND julianday(newer.retrieved_at) <= julianday(:as_of)
                        AND julianday(newer.attached_at) <= julianday(:as_of)
                  )
            """, {"first": first.isoformat(), "end": end.isoformat(), "as_of": as_of.isoformat()})


def _same_nfl_forecast(rush, rec):
    rush_input, rec_input = (_time(row["projection_input_at"]) for row in (rush, rec))
    return (
        rush_input is not None and rush_input == rec_input
        and _time(rush["event_start"]) == _time(rec["event_start"])
        and rush["team"] == rec["team"]
        and abs(_time(rush["projection_at"]) - _time(rec["projection_at"])) <= COMBINATION_MAX_SKEW
    )


def _collect(root, first, end, as_of):
    selected = {}
    for filename, archive_model in ARCHIVES:
        for row in _rows(root / "forecasts" / filename, first, end, as_of):
            model = row["model_version"].split(":")[0]
            sport, market = row["sport"], row["market"]
            if model != archive_model or (
                not (sport == "nba" and market in NBA_MARKETS)
                and not (sport == "nfl" and model == V2 and market in NFL_MARKETS[1:])
            ):
                continue
            start, projection, archive_time = (_time(row[key]) for key in (
                "event_start", "projection_at", "archived_at"))
            if not all((start, projection, archive_time)) or max(projection, archive_time) >= start:
                continue
            projected, actual = (_number(row[key]) for key in ("projected_value", "actual_stat"))
            if projected is None or actual is None:
                continue
            key = (sport, model, row["event_id"], row["player_id"], market)
            order = (projection, archive_time, row["snapshot_id"])
            if key not in selected or order > selected[key][0]:
                selected[key] = (order, row, Sample(projected, actual, _archived_line(row["payload_json"])))

    groups = defaultdict(list)
    for (sport, model, event_id, player_id, market), (_, row, sample) in selected.items():
        groups[(sport, model, market)].append(sample)
        if sport == "nfl" and market == "RUSH_YDS":
            receiving = selected.get((sport, model, event_id, player_id, "REC_YDS"))
            if receiving is not None and _same_nfl_forecast(row, receiving[1]):
                rec = receiving[2]
                # Independent rushing/receiving lines cannot make a combo line.
                groups[(sport, model, "RUSH+REC")].append(
                    Sample(sample.projected + rec.projected, sample.actual + rec.actual, None))
    return groups


def _metrics(samples):
    if not samples:
        return 0, "—", "—", "N/A (0)"
    errors = [sample.actual - sample.projected for sample in samples]
    decisions = [
        (s.actual > s.line) == (s.projected > s.line)
        for s in samples
        if s.line is not None and s.actual != s.line and s.projected != s.line
    ]
    n = len(errors)
    bias = math.fsum(errors) / n
    direction = f"{sum(decisions) / len(decisions):.0%} ({len(decisions)})" if decisions else "N/A (0)"
    return n, f"{math.fsum(map(abs, errors)) / n:.2f}", f"{bias:+.2f}", direction


def export_scorecard(root: Path, *, now=None, report_day=None) -> Path:
    root = Path(root)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    end_day = report_day or now.astimezone(EASTERN).date()
    first_day = end_day - timedelta(days=WINDOW_DAYS - 1)
    first = datetime.combine(first_day, time.min, EASTERN)
    end = datetime.combine(end_day + timedelta(days=1), time.min, EASTERN)
    as_of = min(now, end)
    groups = _collect(root, first, end, as_of)
    lines = [
        "# Prop accuracy · 14 days", "",
        f"{first_day:%b %d, %Y} to {end_day:%b %d, %Y} ET · final results only", "",
        "Bias = actual − projection (+ means projected too low). Direction = same side of an archived book line (N excludes ties). Samples can differ by model.", "",
        "## NBA", "",
        "| Prop | Model | N | MAE | Bias | Direction (N) |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for market in NBA_MARKETS:
        for label, model in NBA_MODELS:
            n, mae, bias, direction = _metrics(groups[("nba", model, market)])
            lines.append(f"| {market} | {label} | {n} | {mae} | {bias} | {direction} |")
    lines.extend(["", "## NFL · v2", "", "| Prop | N | MAE | Bias | Direction (N) |",
                  "| --- | ---: | ---: | ---: | ---: |"])
    for market in NFL_MARKETS:
        n, mae, bias, direction = _metrics(groups[("nfl", V2, market)])
        lines.append(f"| {market} | {n} | {mae} | {bias} | {direction} |")
    lines.extend(["", "RUSH+REC requires both graded yards from the same forecast; no combined market line is inferred."])
    lines.extend(game_line_scorecard(root, load_market_lines(root), first, end, as_of))
    path = root / "reports" / "scorecard.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="historical-data checkout root")
    parser.add_argument("--date", type=date.fromisoformat, help="Eastern window end date")
    args = parser.parse_args(argv)
    print(f"Wrote {export_scorecard(args.root, report_day=args.date)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
