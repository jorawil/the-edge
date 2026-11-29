#!/usr/bin/env python3
"""Strict chronological walk-forward backtest for NBA/NFL game outcomes.

Reads only existing historical-data/<sport>/games.json files. It never calls
an odds API and never writes to historical-data.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

from betting_model.game_features import normalize_games, build_game_features
from betting_model.game_outcomes import fit_win_calibrator, project_game


def _logloss(probabilities: list[float], outcomes: list[int]) -> float:
    eps = 1e-15
    return -sum(y * math.log(max(eps, min(1-eps, p))) +
                 (1-y) * math.log(max(eps, min(1-eps, 1-p)))
                 for p, y in zip(probabilities, outcomes)) / len(outcomes)


def _metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"games_evaluated": 0}
    margin_errors = [r["actual_margin"] - r["projected_margin"] for r in rows]
    total_errors = [r["actual_total"] - r["projected_total"] for r in rows]
    probs = [r["home_win_prob"] for r in rows]
    outcomes = [1 if r["actual_margin"] > 0 else 0 for r in rows]
    naive = [r["naive_home_prob"] for r in rows]
    calibration = []
    # Bucket the predicted winner (home or away), so away favorites are included.
    favorite_probs = [max(p, 1-p) for p in probs]
    favorite_wins = [int((p >= 0.5) == bool(y)) for p,y in zip(probs,outcomes)]
    buckets = [(0.50,0.60,"50-60%"),(0.60,0.70,"60-70%"),
               (0.70,0.80,"70-80%"),(0.80,1.01,"80%+")]
    for low, high, label in buckets:
        selected = [(p,y) for p,y in zip(favorite_probs,favorite_wins) if low <= p < high]
        calibration.append({
            "bucket": label, "games": len(selected),
            "predicted": (sum(p for p,_ in selected)/len(selected)) if selected else None,
            "actual": (sum(y for _,y in selected)/len(selected)) if selected else None,
        })
    return {
        "games_evaluated": len(rows),
        "margin_mae": sum(abs(x) for x in margin_errors)/len(rows),
        "margin_rmse": math.sqrt(sum(x*x for x in margin_errors)/len(rows)),
        "total_mae": sum(abs(x) for x in total_errors)/len(rows),
        "total_rmse": math.sqrt(sum(x*x for x in total_errors)/len(rows)),
        "winner_accuracy_pct": 100*sum((p >= 0.5) == bool(y) for p,y in zip(probs,outcomes))/len(rows),
        "brier_score": sum((p-y)**2 for p,y in zip(probs,outcomes))/len(rows),
        "log_loss": _logloss(probs,outcomes),
        "naive_brier_score": sum((p-y)**2 for p,y in zip(naive,outcomes))/len(rows),
        "naive_log_loss": _logloss(naive,outcomes),
        "calibration": calibration,
    }


def backtest(sport: str, data_path: Path, *, warmup_games: int = 30) -> dict[str, Any]:
    payload = json.loads(data_path.read_text(encoding="utf-8"))
    games = normalize_games(payload)
    features = build_game_features(games, sport)
    history: list[dict[str, Any]] = []
    evaluated = []
    for feature in features:
        # Calibration is fitted only from forecasts generated before this game.
        calibrator = fit_win_calibrator(history, sport)
        forecast = project_game(feature, calibrator=calibrator)
        if len(history) >= warmup_games and feature["actual_margin"] != 0:
            # Historical base-rate comparator is trained on prior games only.
            home_wins = sum(1 for row in history if row["home_win"])
            naive_p = (home_wins + 1.0) / (len(history) + 2.0)
            evaluated.append({
                **forecast,
                "actual_margin": feature["actual_margin"],
                "actual_total": feature["actual_total"],
                "home_win_prob": forecast["home_win_prob"],
                "naive_home_prob": naive_p,
            })
        # Store this game's pre-result model projection for future calibration.
        history.append({
            "projected_margin": forecast["projected_margin"],
            "home_win": feature["actual_margin"] > 0,
        })
    return {"sport": sport, **_metrics(evaluated),
            "warmup_games": warmup_games, "historical_games": len(features)}


def _fmt(value: Any, digits: int = 2) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def render_report(reports: list[dict[str, Any]]) -> str:
    lines = ["# Game Outcomes v1 — Walk-Forward Backtest", "",
             "Strict chronological evaluation; all features and calibration use prior completed games only.", ""]
    for report in reports:
        lines += [f"## {report['sport'].upper()}",
                  f"Games evaluated: **{report.get('games_evaluated',0)}** · "
                  f"Historical games: {report.get('historical_games',0)} · Warm-up: {report.get('warmup_games',0)}", "",
                  "| Metric | Model | Naive home-win baseline |",
                  "|:--|--:|--:|",
                  f"| Margin MAE | {_fmt(report.get('margin_mae'))} | — |",
                  f"| Margin RMSE | {_fmt(report.get('margin_rmse'))} | — |",
                  f"| Total MAE | {_fmt(report.get('total_mae'))} | — |",
                  f"| Total RMSE | {_fmt(report.get('total_rmse'))} | — |",
                  f"| Winner accuracy | {_fmt(report.get('winner_accuracy_pct'))}% | — |",
                  f"| Brier score | {_fmt(report.get('brier_score'),4)} | {_fmt(report.get('naive_brier_score'),4)} |",
                  f"| Log loss | {_fmt(report.get('log_loss'),4)} | {_fmt(report.get('naive_log_loss'),4)} |", "",
                  "| Favorite win-probability bucket | Games | Avg predicted | Actual favorite win % |",
                  "|:--|--:|--:|--:|"]
        for bucket in report.get("calibration", []):
            predicted = "—" if bucket["predicted"] is None else f"{100*bucket['predicted']:.1f}%"
            actual = "—" if bucket["actual"] is None else f"{100*bucket['actual']:.1f}%"
            lines.append(f"| {bucket['bucket']} | {bucket['games']} | {predicted} | {actual} |")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, default=Path("historical-data/data"))
    parser.add_argument("--warmup-games", type=int, default=30)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.warmup_games < 1:
        parser.error("--warmup-games must be positive")
    reports = []
    for sport in ("nba", "nfl"):
        path = args.data_root / sport / "games.json"
        if not path.is_file():
            raise SystemExit(f"missing historical input: {path}")
        reports.append(backtest(sport, path, warmup_games=args.warmup_games))
    report = render_report(reports)
    print(report)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
