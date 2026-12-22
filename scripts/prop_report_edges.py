"""Read-only joins and screening for the mobile player-prop table."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
if __package__:
    from .collect_propline_props import BOOKS, normalize_name
else:
    from collect_propline_props import BOOKS, normalize_name

THRESHOLDS = {
    "nba": {"PRA": "2.0", "PA": "2.0", "REB": "0.7", "AST": "0.7"},
    "nfl": {"RUSH+REC": "6.0", "RUSH_YDS": "6.0", "REC_YDS": "6.0", "PASS_YDS": "15.0"},
}
BOOK_ORDER = {book: index for index, book in enumerate(BOOKS)}
BOOK_LABEL = {"fanduel": "FD", "draftkings": "DK"}
OUTLIER_RATIO = Decimal("0.40")
OUTLIER_FLOORS = {
    "nba": {"PRA": Decimal("4.0"), "PA": Decimal("4.0"),
            "REB": Decimal("2.5"), "AST": Decimal("2.5")},
    "nfl": {market: Decimal("15") for market in THRESHOLDS["nfl"]},
}


def _time(value):
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result if result.utcoffset() is not None else None
    except (ValueError, TypeError):
        return None


def _decimal(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def screen_edges(league, players, quotes, as_of):
    """Return ranked edges and quarantined candidates using the same archived quote."""
    by_id = defaultdict(list)
    by_name = defaultdict(list)
    for player in players:
        event = str(player["event_id"])
        by_id[event, str(player["player_id"])].append(player)
        by_name[event, normalize_name(player["name"])].append(player)
    selected = {}
    for quote in quotes:
        market = quote.get("market")
        if quote.get("league") != league or market not in THRESHOLDS[league]:
            continue
        event = str(quote.get("event_id"))
        start = _time(quote.get("start_at"))
        captured = _time(quote.get("captured_at"))
        if not start or not captured or not captured <= as_of < start:
            continue
        player_id = quote.get("player_id")
        matches = by_id.get((event, str(player_id))) if player_id else by_name.get(
            (event, normalize_name(quote.get("player", "")))
        )
        if not matches or len(matches) != 1:
            continue
        player = matches[0]
        if start != _time(player.get("start_at")):
            continue
        line = _decimal(quote.get("line"))
        projection = _decimal(player["values"].get(market))
        book = str(quote.get("book") or "").lower()
        if line is None or line <= 0 or projection is None or book not in BOOK_ORDER:
            continue
        key = event, str(player["player_id"]), market
        priority = (BOOK_ORDER[book], -captured.timestamp(), book)
        if key not in selected or priority < selected[key][0]:
            selected[key] = priority, player, quote, projection, line
    edges, outliers = [], []
    for (_, _, market), ((_, _, book), player, quote, projection, line) in selected.items():
        gap = round(projection - line, 9)
        threshold = Decimal(THRESHOLDS[league][market])
        if abs(gap) < threshold or (market == "PASS_YDS" and gap > 0):
            continue
        side = "Over" if gap > 0 else "Under"
        price = quote.get("over_price" if gap > 0 else "under_price")
        label = BOOK_LABEL.get(book, f"{book} fallback")
        market_cell = f"{line:g} ({label})"
        if abs(gap) >= OUTLIER_FLOORS[league][market] and abs(gap) > line * OUTLIER_RATIO:
            outliers.append((abs(gap) / line, (
                player["name"], player["team"], market, f"{projection:g}", market_cell,
                f"{gap:+.1f}",
            )))
            continue
        if price is not None:
            odds = _decimal(price)
            if odds is not None and odds == odds.to_integral_value():
                market_cell += f" {int(odds):+d}"
        spread = _decimal(player.get("spread"))
        flags = [f for f in player.get("flags", ()) if f in {
            "B2B", "DAY_TO_DAY", "QUESTIONABLE", "DOUBTFUL", "ROLE FLIP", "⚠️ BACKUP QB", "v4 STALE",
        }]
        if spread is not None and abs(spread) >= Decimal("9.5"):
            flags.insert(0, "⚠️ BLOWOUT")
        strength = abs(gap) / threshold
        edges.append((strength, (player["name"], player["team"], market, side,
                                market_cell, f"{strength:.1f}×", f"{gap:+.1f}",
                                ", ".join(flags) or "—")))
    edges.sort(key=lambda item: (-item[0], item[1][0].casefold(), item[1][1], item[1][2]))
    outliers.sort(key=lambda item: (-item[0], item[1][0].casefold(), item[1][1], item[1][2]))
    return [row for _, row in edges[:10]], [row for _, row in outliers]


def top_edges(league, players, quotes, as_of):
    """Keep existing list-returning API for eligible rows only."""
    return screen_edges(league, players, quotes, as_of)[0]
