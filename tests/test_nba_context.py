from datetime import date, datetime, timezone

from scripts.nba_context import back_to_back_teams, context_from_rows, is_blowout


def test_b2b_uses_eastern_dates_and_team_aliases():
    day = date(2026, 12, 17)
    games = [
        {"date_utc": "2026-12-17T03:30Z", "home": "GSW", "scores": {"GSW": 100, "PHX": 99}},
        {"scheduled_start_utc": "2026-12-18T04:55Z", "home_team": "GS", "away_team": "BOS"},
        {"scheduled_start_utc": "2026-12-18T02:00Z", "home_team": "LAL", "away_team": "NY"},
        {"date_utc": "2026-12-17T00:35Z", "home_team": "LAL", "away_team": "BOS", "status": "Postponed"},
        {"date_utc": "2026-12-16T04:00Z", "home_team": "NYK", "away_team": "ATL"},
    ]
    assert back_to_back_teams(games, day) == {"GS"}


def test_market_has_priority_and_spread_disagreement_threshold():
    now = datetime(2026, 12, 17, 20, tzinfo=timezone.utc)
    row = dict(event_id="1", sport="nba", home_team="NY", away_team="GS",
               scheduled_start_utc="2026-12-18T01:00Z", fair_home_spread=-6.5)
    quote = dict(row, market_home_spread=-10.5, market_total=220,
                 spread_captured_at_utc="2026-12-17T19:55Z", total_captured_at_utc="2026-12-17T19:55Z")
    def result(fair, market):
        return context_from_rows([fair], {("nba", "1"): market}, [], now.date(), now)["1"]
    assert result(row, quote) == {"b2b_teams": set(), "blowout": True, "check_news": True}
    assert result(row, dict(quote, market_home_spread=-10.49))["check_news"] is False
    assert result(row, dict(quote, spread_captured_at_utc="2026-12-17T20:31Z"))["blowout"] is False
    assert is_blowout(None, 10.5)
    assert not is_blowout(0, 10.5)


def test_report_prints_game_flags_and_team_specific_player_tags(tmp_path, monkeypatch):
    from scripts import export_daily_reports as report

    now = datetime(2026, 12, 17, 20, tzinfo=timezone.utc)
    start = "2026-12-18T01:00Z"
    fair = dict(sport="nba", event_id="g", home_team="GS", away_team="BOS", scheduled_start_utc=start,
                fair_home_spread=-6.5, projected_total=220, forecast_timestamp="2026-12-17T19:31Z")
    history = [{"home": "GSW", "scores": {"GSW": 101, "NY": 99}, "date_utc": "2026-12-17T03:30Z"}]
    quote = dict(fair, market_home_spread=-10.5, captured_at_utc="2026-12-17T19:55Z")
    players = [
        dict(event_id="g", player_id=team, player_name=team, team=team, market="PTS",
             projected_value=20, projected_opportunity=32)
        for team in ("GS", "BOS")
    ]
    monkeypatch.setattr(report, "_forecast_rows",
                        lambda root, archive, *args, **kwargs: players if archive == "forecast_archive.sqlite.gz" else [])
    monkeypatch.setattr(report, "_game_rows", lambda *a: [fair])
    monkeypatch.setattr(report, "load_market_lines", lambda *a: {("nba", "g"): quote})
    monkeypatch.setattr(report, "read_schedule_history", lambda *a: history)
    markdown = report._nba_report(tmp_path, now.date(), now)
    assert "BOS @ GS · B2B: GS · BLOWOUT · ⚠️ CHECK NEWS" in markdown
    assert "| GS | GS | 24+ min, B2B, BLOWOUT |" in markdown
    assert "| BOS | BOS | 24+ min, BLOWOUT |" in markdown
    assert "| 2:31 PM |" in markdown
