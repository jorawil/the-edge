"""Export a read-only, 14-day accuracy scorecard for props and game lines."""
from __future__ import annotations

import argparse
import gzip
import json
import math
import shutil
import sqlite3
import tempfile
import unicodedata
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

if __package__:
    from .collect_espn_game_lines import load_market_lines
    from .collect_propline_props import load_props
    from .game_line_grading import game_line_scorecard
else:
    from collect_espn_game_lines import load_market_lines
    from collect_propline_props import load_props
    from game_line_grading import game_line_scorecard


EASTERN = ZoneInfo("America/New_York")
WINDOW_DAYS = 14
V2 = "opportunity-rate-v2"
V3 = "opportunity-rate-v3-pregame"
V4 = "opportunity-rate-v4"
V5 = "opportunity-rate-v5-shadow"
ARCHIVES = (
    ("forecast_archive.sqlite.gz", V2),
    ("opportunity_rate_v3_shadow.sqlite.gz", V3),
    ("opportunity_rate_v4_shadow.sqlite.gz", V4),
    ("opportunity_rate_v5_shadow.sqlite.gz", V5),
)
NBA_MARKETS = ("PRA", "PA", "REB", "AST", "PTS")
NBA_ARCHIVED_MARKETS = frozenset(NBA_MARKETS) - {"PA"}
NFL_MARKETS = ("RUSH+REC", "RUSH_YDS", "REC_YDS", "PASS_YDS")
NBA_MODELS = (("v2", V2), ("v3-pregame", V3), ("v4", V4), ("v5", V5))
# Daily v2 calculates the two legs consecutively, but doesn't store a run ID.
# Require the same forecast-input timestamp and near-simultaneous projections.
COMBINATION_MAX_SKEW = timedelta(seconds=1)


@dataclass(frozen=True)
class Sample:
    projected: float
    actual: float
    line: float | None
    over_price: float | None = None
    under_price: float | None = None


@dataclass(frozen=True)
class PropQuote:
    line: float
    over_price: float | None
    under_price: float | None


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


def _american_odds(value) -> float | None:
    price = _number(value)
    # American odds are +100 or greater, or -100 or less.
    return price if price is not None and abs(price) >= 100 else None


def _payload(payload: str) -> dict:
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _archived_line(data: dict) -> float | None:
    """Use a documented sportsbook line, never a projection or implied line."""
    if not isinstance(data.get("book"), str) or not data["book"].strip():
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
                SELECT s.*,r.actual_stat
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


def _same_v2_revision(rush, rec):
    rush_input, rec_input = (_time(row["projection_input_at"]) for row in (rush, rec))
    return (
        rush_input is not None and rush_input == rec_input
        and _time(rush["event_start"]) == _time(rec["event_start"])
        and rush["team"] == rec["team"]
        and abs(_time(rush["projection_at"]) - _time(rec["projection_at"])) <= COMBINATION_MAX_SKEW
    )


def _same_player_game(a, b):
    return (
        (a["sport"], a["event_id"], a["player_id"], a["team"])
        == (b["sport"], b["event_id"], b["player_id"], b["team"])
        and _time(a["event_start"]) == _time(b["event_start"])
    )


def _same_pa_revision(model, pts, ast):
    pts_row, ast_row = pts[1], ast[1]
    if not _same_player_game(pts_row, ast_row):
        return False
    if model == V2:
        return _same_v2_revision(pts_row, ast_row)
    capture = _time(pts[3].get("lineup_captured_at"))
    return (
        capture is not None and capture == _time(ast[3].get("lineup_captured_at"))
        and (model not in (V4, V5) or pts[0][0] == ast[0][0])
    )


def _latest_pa_pair(model, entries, *, parents=None, parent_model=V3):
    candidates = []
    for pts in entries.get("PTS", ()):
        for ast in entries.get("AST", ()):
            if not _same_pa_revision(model, pts, ast):
                continue
            if parents is not None and not _same_pa_revision(
                parent_model, parents[pts[1]["snapshot_id"]], parents[ast[1]["snapshot_id"]],
            ):
                continue
            candidates.append((pts, ast))
    return max(candidates, key=lambda pair: (max(pair[0][0], pair[1][0]), min(pair[0][0], pair[1][0])),
               default=None)


def _combined(first, second):
    # Independent prop lines cannot make a combo line.
    return Sample(first.projected + second.projected, first.actual + second.actual, None)


def _matched_parent(child, parents_by_id, parent_key):
    parent_id = child[3].get(parent_key)
    parent = parents_by_id.get(parent_id) if isinstance(parent_id, str) else None
    if parent is None:
        return None
    if (not _same_player_game(parent[1], child[1]) or parent[1]["market"] != child[1]["market"]
            or parent[0][0] > child[0][0] or parent[2].actual != child[2].actual):
        return None
    return parent


def _name(value):
    plain = unicodedata.normalize("NFKD", str(value or "")).casefold()
    return "".join(c for c in plain if c.isascii() and c.isalnum())


def _prop_lines(rows, as_of, identities):
    """Pick one unambiguous pre-tip quote per game/player/market across models."""
    latest = {}
    for quote in rows:
        start, captured = (_time(quote.get(field)) for field in ("start_at", "captured_at"))
        line = _number(quote.get("line"))
        book = quote.get("book")
        identity = tuple(str(quote.get(field) or "") for field in (
            "league", "event_id", "player_id", "market"))
        if not identity[2]:
            candidates = identities.get((*identity[:2], start, _name(quote.get("player"))), set())
            if len(candidates) == 1:
                identity = (*identity[:2], next(iter(candidates)), identity[3])
        if (not all(identity) or not book or start is None or captured is None
                or not captured < start or captured > as_of or line is None or line < 0):
            continue
        key = (*identity, start)
        rank = {"fanduel": 2, "draftkings": 1}.get(book, 0)
        order = (rank, captured, book)
        if key not in latest or order > latest[key][0]:
            latest[key] = (order, PropQuote(line, _american_odds(quote.get("over_price")),
                                           _american_odds(quote.get("under_price"))))
    return {key: value[1] for key, value in latest.items()}


def _with_prop_line(sample, row, market, prop_lines):
    key = (*(str(row[field]) for field in ("sport", "event_id", "player_id")),
           market, _time(row["event_start"]))
    quote = prop_lines.get(key)
    if quote is None:
        return sample
    return Sample(sample.projected, sample.actual, quote.line, quote.over_price, quote.under_price)


def _collect(root, first, end, as_of):
    identities = defaultdict(set)
    selected = {}
    pa_revisions = defaultdict(lambda: defaultdict(list))
    v3_by_id, v4_by_id, v4_rows, v5_rows = {}, {}, [], []
    for filename, archive_model in ARCHIVES:
        for row in _rows(root / "forecasts" / filename, first, end, as_of):
            model = row["model_version"].split(":")[0]
            sport, market = row["sport"], row["market"]
            if model != archive_model or (
                not (sport == "nba" and market in NBA_ARCHIVED_MARKETS)
                and not (sport == "nfl" and model == V2 and market in NFL_MARKETS[1:])
            ):
                continue
            start, projection, archive_time = (_time(row[key]) for key in (
                "event_start", "projection_at", "archived_at"))
            if not all((start, projection, archive_time)) or max(projection, archive_time) >= start:
                continue
            player_name = row["player_name"] if "player_name" in row.keys() else None
            if player_name and row["player_id"]:
                identities[(sport, str(row["event_id"]), start, _name(player_name))].add(str(row["player_id"]))
            projected, actual = (_number(row[key]) for key in ("projected_value", "actual_stat"))
            if projected is None or actual is None:
                continue
            key = (sport, model, row["event_id"], row["player_id"], market)
            order = (projection, archive_time, row["snapshot_id"])
            metadata = _payload(row["payload_json"])
            entry = (order, row, Sample(projected, actual, _archived_line(metadata)), metadata)
            if key not in selected or order > selected[key][0]:
                selected[key] = entry
            if sport == "nba":
                if market in ("PTS", "AST"):
                    pa_revisions[(model, row["event_id"], row["player_id"])][market].append(entry)
                if model == V3:
                    v3_by_id[row["snapshot_id"]] = entry
                elif model == V4:
                    v4_by_id[row["snapshot_id"]] = entry
                    v4_rows.append(entry)
                elif model == V5:
                    v5_rows.append(entry)

    prop_lines = _prop_lines(load_props(root), as_of, identities)
    groups = defaultdict(list)
    for (sport, model, event_id, player_id, market), (_, row, sample, _) in selected.items():
        groups[(sport, model, market)].append(_with_prop_line(sample, row, market, prop_lines))
        if sport == "nfl" and market == "RUSH_YDS":
            receiving = selected.get((sport, model, event_id, player_id, "REC_YDS"))
            if receiving is not None and _same_v2_revision(row, receiving[1]):
                rec = receiving[2]
                groups[(sport, model, "RUSH+REC")].append(
                    _with_prop_line(_combined(sample, rec), row, "RUSH+REC", prop_lines))
    for (model, _, _), entries in pa_revisions.items():
        if pair := _latest_pa_pair(model, entries):
            groups[("nba", model, "PA")].append(
                _with_prop_line(_combined(pair[0][2], pair[1][2]), pair[0][1], "PA", prop_lines))

    return (groups,
            _matched_samples(v4_rows, v3_by_id, "v3_snapshot_id", V3, V4),
            _matched_samples(v5_rows, v4_by_id, "v4_snapshot_id", V4, V5))


def _matched_samples(children, parents_by_id, parent_key, parent_model, child_model):
    joined, matched_pa, parents = {}, defaultdict(lambda: defaultdict(list)), {}
    for child in children:
        if (parent := _matched_parent(child, parents_by_id, parent_key)) is None:
            continue
        order, row, _, _ = child
        event, player, market = (row[key] for key in ("event_id", "player_id", "market"))
        key = (event, player, market)
        if key not in joined or order > joined[key][1][0]:
            joined[key] = (parent, child)
        if market in ("PTS", "AST"):
            matched_pa[(event, player)][market].append(child)
            parents[row["snapshot_id"]] = parent

    matched = defaultdict(list)
    for (_, _, market), (parent, child) in joined.items():
        matched[market].append((parent[2], child[2]))
    for entries in matched_pa.values():
        if pair := _latest_pa_pair(child_model, entries, parents=parents, parent_model=parent_model):
            pts, ast = pair
            pts_parent, ast_parent = (parents[leg[1]["snapshot_id"]] for leg in pair)
            matched["PA"].append((_combined(pts_parent[2], ast_parent[2]), _combined(pts[2], ast[2])))
    return matched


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


CUSHION_MARKETS = {"PRA": 2.0, "PA": 2.0, "REB": 0.7, "AST": 0.7}


@dataclass
class CushionResults:
    wins: int = 0
    losses: int = 0
    pushes: int = 0
    priced_returns: list[float] = field(default_factory=list)

    def add(self, result, price):
        if result == "W":
            self.wins += 1
        elif result == "L":
            self.losses += 1
        else:
            self.pushes += 1
        if price is not None:
            # Flat 1-unit stake at the archived American odds. Pushes return
            # the stake (zero profit); unpriced picks cannot contribute ROI.
            net = (price / 100 if price > 0 else 100 / abs(price)) if result == "W" else (
                -1.0 if result == "L" else 0.0)
            self.priced_returns.append(net)

    def cells(self):
        decisions = self.wins + self.losses
        rate = f"{self.wins / decisions:.0%}" if decisions else "N/A"
        priced_n = len(self.priced_returns)
        net = math.fsum(self.priced_returns)
        units = f"{net:+.2f}" if priced_n else "N/A"
        roi = f"{net / priced_n:+.1%}" if priced_n else "N/A"
        return (f"{self.wins}-{self.losses}-{self.pushes} | {rate} | {priced_n} | "
                f"{units} | {roi}")


def _cushion_table(groups):
    counts = defaultdict(CushionResults)
    stat_counts = defaultdict(CushionResults)
    for market, threshold in CUSHION_MARKETS.items():
        for sample in groups[("nba", V4, market)]:
            if sample.line is None or sample.projected == sample.line:
                continue
            gap = sample.projected - sample.line
            side = "Over" if gap > 0 else "Under"
            price = sample.over_price if side == "Over" else sample.under_price
            actual_gap = sample.actual - sample.line
            result = "P" if actual_gap == 0 else ("W" if (actual_gap > 0) == (gap > 0) else "L")
            buckets = ["All"]
            if round(abs(gap), 9) >= threshold:
                buckets.append("Qualified")
            for bucket in buckets:
                counts[(bucket, side)].add(result, price)
                stat_counts[(bucket, market, side)].add(result, price)
    lines = [
        "", "### Prop Direction by Cushion", "",
        "NBA v4 · PRA/PA/REB/AST only. Legacy Qualified: ≥2.0 PRA/PA or ≥0.7 REB/AST (unchanged for comparison).",
        "These are historical projection directions, not a record of published Top Edges or placed bets.",
        "Net Units and ROI use the selected archived PropLine quote's price for the projected side (flat 1 unit risked per priced pick). Odds N is the ROI stake denominator; pushes return the stake, and missing/invalid odds are excluded from ROI but not W-L-P. Win % excludes pushes. No assumed -110.", "",
        "| Bucket | Side | W-L-P | Win % | Odds N | Net Units | ROI |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for bucket in ("All", "Qualified"):
        for side in ("Over", "Under"):
            lines.append(f"| {bucket} | {side} | {counts[(bucket, side)].cells()} |")
    lines.extend(["", "#### Stat / side breakdown", "",
                  "| Prop | Bucket | Side | W-L-P | Win % | Odds N | Net Units | ROI |",
                  "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |"])
    for market in ("REB", "AST", "PA", "PRA"):
        for bucket in ("All", "Qualified"):
            for side in ("Over", "Under"):
                lines.append(f"| {market} | {bucket} | {side} | {stat_counts[(bucket, market, side)].cells()} |")
    return lines


def _matched_line(market, pairs):
    n = len(pairs)
    if not n:
        return f"| {market} | 0 | — | — | — | — | — |"
    v3, v4 = ([s.actual - s.projected for s in samples] for samples in zip(*pairs))
    v3_mae, v4_mae = (math.fsum(map(abs, errors)) / n for errors in (v3, v4))
    return (f"| {market} | {n} | {v3_mae:.2f} | {v4_mae:.2f} | {v4_mae - v3_mae:+.2f} | "
            f"{math.fsum(v3) / n:+.2f} | {math.fsum(v4) / n:+.2f} |")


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
    groups, matched, matched_v5 = _collect(root, first, end, as_of)
    lines = [
        "# Prop accuracy · 14 days", "",
        f"{first_day:%b %d, %Y} to {end_day:%b %d, %Y} ET · final results only", "",
        "Bias = actual − projection (+ means projected too low). Direction = same side of an archived book line (N excludes ties). Samples can differ by model; v5 is the shadow model.", "",
        "## NBA", "",
        "| Prop | Model | N | MAE | Bias | Direction (N) |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for market in NBA_MARKETS:
        for label, model in NBA_MODELS:
            n, mae, bias, direction = _metrics(groups[("nba", model, market)])
            lines.append(f"| {market} | {label} | {n} | {mae} | {bias} | {direction} |")
    lines.extend([
        "", "PA requires both graded legs from the same pre-tip revision.",
        "", "### NBA matched · v3-pregame vs v4", "",
        "v4 includes prior shadow runs. Only exact graded v3 parents of v4 forecasts. Δ = v4 MAE − v3 MAE, before rounding.",
        "",
        "| Prop | N | v3 MAE | v4 MAE | Δ MAE | v3 Bias | v4 Bias |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    lines.extend(_matched_line(market, matched[market]) for market in NBA_MARKETS)
    lines.extend([
        "", "### NBA matched · v4 vs v5 shadow", "",
        "Only exact graded v4 parents of v5 forecasts. Δ = v5 MAE − v4 MAE, before rounding.",
        "",
        "| Prop | N | v4 MAE | v5 MAE | Δ MAE | v4 Bias | v5 Bias |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    lines.extend(_matched_line(market, matched_v5[market]) for market in NBA_MARKETS)
    lines.extend(["", "## NFL · v2", "", "| Prop | N | MAE | Bias | Direction (N) |",
                  "| --- | ---: | ---: | ---: | ---: |"])
    for market in NFL_MARKETS:
        n, mae, bias, direction = _metrics(groups[("nfl", V2, market)])
        lines.append(f"| {market} | {n} | {mae} | {bias} | {direction} |")
    lines.extend(["", "RUSH+REC requires both graded yards from the same forecast; no combined market line is inferred."])
    lines.extend(_cushion_table(groups))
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
