from datetime import datetime, timedelta, timezone

from scripts.nfl_weather_archive import capture_weather, load_weather, weather_adjusted_game

KICKOFF = datetime(2026, 12, 19, 22, tzinfo=timezone.utc)
PRE = KICKOFF - timedelta(minutes=30)
GAME = {
    "sport": "nfl", "event_id": "123", "away_team": "SEA", "home_team": "PHI",
    "scheduled_start_utc": "2026-12-19T22:00:00Z", "fair_home_spread": -3,
    "projected_total": 45,
}


def test_weather_capture_is_saved_before_kickoff_and_retained_on_outage(tmp_path):
    receive = PRE + timedelta(seconds=4)
    clock = iter((PRE, receive))
    def observe(games):
        assert games == [GAME]
        return {"123": ("⚠️ WIND 22mph", -3)}
    saved = capture_weather(tmp_path, [GAME], observe=observe, clock=lambda: next(clock))
    assert saved["123"]["captured_at_utc"] == receive.isoformat()
    no_data = capture_weather(tmp_path, [GAME], observe=lambda _: {"123": ("N/A", 0)},
                              clock=lambda: PRE + timedelta(minutes=5))
    assert no_data == saved == load_weather(tmp_path)
    assert weather_adjusted_game(GAME, saved, PRE) == (GAME, "N/A")
    adjusted, tag = weather_adjusted_game(GAME, saved, KICKOFF)
    assert adjusted == {**GAME, "projected_total": 42}
    assert tag == "⚠️ WIND 22mph (-3.0)"
    assert GAME["projected_total"] == 45
    assert weather_adjusted_game({**GAME, "away_team": "DAL"}, saved, KICKOFF) == (
        {**GAME, "away_team": "DAL"}, "N/A")
    rescheduled = {**GAME, "scheduled_start_utc": "2026-12-19T23:00:00Z"}
    assert weather_adjusted_game(rescheduled, saved, KICKOFF) == (rescheduled, "N/A")


def test_kickoff_during_fetch_cannot_override_or_create_weather(tmp_path):
    clock = iter((PRE, KICKOFF))
    assert capture_weather(tmp_path, [GAME], observe=lambda _: {"123": ("⚠️ WIND 22mph", -3)},
                           clock=lambda: next(clock)) == {}
    def must_not_fetch(_):
        raise AssertionError("weather fetch after kickoff")
    assert capture_weather(tmp_path, [GAME], observe=must_not_fetch, clock=lambda: KICKOFF) == {}
    assert not (tmp_path / "forecasts").exists()
