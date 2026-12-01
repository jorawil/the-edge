import importlib.util
from pathlib import Path


_spec = importlib.util.spec_from_file_location(
    "backtest_opportunity_rate_v3",
    Path(__file__).parents[1] / "scripts" / "backtest_opportunity_rate_v3.py",
)
_backtest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_backtest)
_WalkForwardIndex = _backtest._WalkForwardIndex


def _game(day, *, starter=True, points="20", dnp=False, time="00:00:00"):
    return {
        "season_type_id": 2,
        "date_utc": f"{day}T{time}Z",
        "players": [{
            "athlete_id": "p1", "starter": starter, "dnp": dnp,
            "category": "", "stats": {} if dnp else {
                "points": points, "minutes": "30",
                "rebounds": "5", "assists": "4",
                "threePointFieldGoalsMade-threePointFieldGoalsAttempted": "2-5",
            },
        }],
    }


def test_incremental_index_keeps_player_timestamp_history_but_role_is_prior_date_only():
    games = {
        str(day): _game(f"2026-11-{day:02d}", starter=True)
        for day in range(1, 6)
    }
    games["same_date_early"] = _game(
        "2026-11-10", starter=False, points="100", time="08:00:00"
    )
    games["future"] = _game("2026-11-11", starter=False, points="100")

    index = _WalkForwardIndex(games)
    index.advance("2026-11-10T12:00:00Z")

    # Existing player history remains timestamp-based, so the earlier game
    # on the target date is visible to the player projection.
    history = index.player_history("p1", "PTS")
    assert len(history) == 6
    assert history[-1]["event_id"] == "same_date_early"

    # Role classification and the role pool use date < target date, so neither
    # the same-date early game nor the future game may enter either prior.
    context = index.role_context("p1", "PTS", "2026-11-10T12:00:00Z")
    assert context["role"]["role"] == "starter"
    assert context["role"]["evidence_games"] == 5
    assert context["role_prior"]["n_player_games"] == 5
    assert abs(context["role_prior"]["prior_efficiency"] - (20 / 30)) < 1e-12
