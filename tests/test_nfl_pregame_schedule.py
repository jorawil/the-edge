"""Week 16–17 holiday and ordinary NFL kickoffs have an on-time ET sweep."""
from datetime import datetime, timedelta
from pathlib import Path
import re


def test_kickoff_windows_have_nominal_sweep_after_inactive_deadline():
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/collect-nfl-pregame.yml").read_text()
    crons = re.findall(r"cron: '([^']+)'\s+timezone: America/New_York", workflow)
    assert crons

    def field(value, expression):
        return expression == "*" or str(value) in expression.split(",")

    def fires(when):
        dow = (when.weekday() + 1) % 7
        return any(all(field(value, expr) for value, expr in zip(
            [when.minute, when.hour, when.day, when.month, dow], cron.split()
        )) for cron in crons)

    kickoffs = [
        "2026-12-24 20:15", "2026-12-25 13:00", "2026-12-25 16:30", "2026-12-25 20:15",
        "2026-12-26 16:30", "2026-12-26 20:00",
        "2026-12-27 13:00", "2026-12-27 16:05", "2026-12-27 16:25", "2026-12-27 20:20",
        "2026-12-28 20:15", "2026-12-31 20:15", "2027-01-02 16:30", "2027-01-02 20:00",
        "2027-01-03 13:00", "2027-01-03 16:05", "2027-01-03 16:25", "2027-01-03 20:20",
        "2026-12-19 17:00",
    ]
    for kickoff in kickoffs:
        start = datetime.fromisoformat(kickoff)
        assert any(fires(start - timedelta(minutes=m)) for m in range(60, 76)), kickoff


def test_pregame_publisher_merges_quotes_before_render_and_refreshes_nfl_only():
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/collect-nfl-pregame.yml").read_text()
    assert workflow.index('merge_report_props "$history" "$markets"') < workflow.index("python scripts/export_daily_reports.py")
    assert 'generate_pregame_forecasts --sport nfl --days 1' in workflow
    assert '--nfl-slate-date "$slate_date"' in workflow
    assert '--nfl-inactives "$history/$snapshot"' in workflow
    assert 'git -C "$history" reset --hard FETCH_HEAD' in workflow
