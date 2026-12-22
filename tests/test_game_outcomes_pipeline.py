import json,sqlite3,sys
from datetime import datetime,timezone
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import generate_game_outcomes as gen
import grade_game_outcomes as grade
import diagnose_game_outcomes as diag
from betting_model.game_outcomes_archive import archive_forecast
def game(i,d,h,a,hs,aws):
 return {"id":i,"date_utc":d+"T00:00:00Z","home":h,"scores":{h:hs,a:aws},"status":"Final","source":"fixture","retrieved_at":"2026-11-01T00:00:00Z","season_year":2026}
def seed(db,eid,start):
 return archive_forecast({"sport":"nba","event_id":eid,"home_team":"AAA","away_team":"BBB","scheduled_start_utc":start,"projected_home_score":110,"projected_away_score":105,"projected_margin":5,"fair_home_spread":-5,"projected_total":215,"home_win_prob":.6,"away_win_prob":.4,"fair_home_ml":-150,"fair_away_ml":150,"model_version":"game-outcomes-v1","forecast_timestamp":"2026-10-31T12:00:00Z","input_cutoff_timestamp":"2026-10-31T12:00:00Z","source":"fixture","warnings":[]},db)
def test_daily_generation_archives_fresh_forecast_for_existing_event(tmp_path,monkeypatch):
 root=tmp_path/"data";(root/"nba").mkdir(parents=True);(root/"nfl").mkdir()
 (root/"nba"/"games.json").write_text(json.dumps({"games":{"h1":game("h1","2026-10-20","AAA","BBB",112,100),"h2":game("h2","2026-10-22","BBB","AAA",101,99)}}));(root/"nfl"/"games.json").write_text('{"games":{}}')
 e={"id":"up1","date":"2026-11-02T19:00:00Z","season":{"year":2026},"status":{"type":{"completed":False}},"competitions":[{"competitors":[{"homeAway":"home","team":{"abbreviation":"AAA"}},{"homeAway":"away","team":{"abbreviation":"BBB"}}]}]}
 monkeypatch.setattr(gen,"schedule",lambda sport,day,days,fetcher:[e] if sport=="nba" else [])
 db=tmp_path/"g.sqlite";now=datetime(2026,11,1,12,tzinfo=timezone.utc)
 a=gen.generate(root,db,"r1",now=now)
 next_day=datetime(2026,11,2,12,tzinfo=timezone.utc)
 b=gen.generate(root,db,"r2",now=next_day)
 assert a["sports"]["nba"]["archived"]==1 and b["sports"]["nba"]["archived"]==1 and a["external_odds_calls"]==0
 assert "fair_home_spread" in a["forecasts"][0]
 with sqlite3.connect(db) as c:
  rows=c.execute("select forecast_timestamp from game_forecasts order by forecast_timestamp").fetchall()
  assert len(rows)==2 and rows[0][0]!=rows[1][0]
def test_grading_and_diagnostic_markdown(tmp_path):
 root=tmp_path/"data";(root/"nba").mkdir(parents=True);(root/"nfl").mkdir()
 (root/"nba"/"games.json").write_text(json.dumps({"games":{"g1":game("g1","2026-11-01","AAA","BBB",112,100)}}));(root/"nfl"/"games.json").write_text('{"games":{}}')
 db=tmp_path/"g.sqlite";seed(db,"g1","2026-11-01T18:00:00Z")
 r=grade.grade(root,db,"t",datetime(2026,11,2,tzinfo=timezone.utc))
 assert r["sports"]["nba"]["newly_graded"]==1 and r["sports"]["nba"]["cumulative"]["graded_games"]==1
 assert grade.grade(root,db,"t2",datetime(2026,11,2,tzinfo=timezone.utc))["sports"]["nba"]["newly_graded"]==0
 md=diag.render_markdown(diag.build_report(db));assert "NBA" in md and "Favorite bucket" in md and "Latest upcoming slate" in md
def test_player_prop_archive_untouched(tmp_path):
 p=tmp_path/"forecast_archive.sqlite.gz";p.write_bytes(b"untouched");seed(tmp_path/"g.sqlite","g2","2026-11-02T18:00:00Z");assert p.read_bytes()==b"untouched"


def test_calibrator_skips_only_unused_intermediate_fits(monkeypatch):
    from datetime import date, datetime, timedelta, timezone
    from betting_model.game_features import build_game_features
    from betting_model.game_outcomes import fit_win_calibrator, project_game
    from scripts import generate_game_outcomes as generate

    # >50 decisions exercise the actual logistic fit, not the default scale.
    origin = date(2025, 1, 1)
    games = [
        {"id": str(i), "date_utc": (origin + timedelta(days=i)).isoformat() + "T18:00:00Z",
         "home": "A" if i % 2 else "B",
         "scores": {"A": 95 + (i * 7) % 36, "B": 96 + (i * 13) % 31}}
        for i in range(92)
    ]
    for sport in ("nba", "nfl"):
        start = datetime(2025, 3, 30, tzinfo=timezone.utc)
        prior = []
        for row in build_game_features(games, sport):
            if datetime.fromisoformat(row["scheduled_start_utc"].replace("Z", "+00:00")) >= start:
                continue
            legacy = project_game(row, calibrator=fit_win_calibrator(prior, sport))
            prior.append({"projected_margin": legacy["projected_margin"], "home_win": row["actual_margin"] > 0})
        expected = fit_win_calibrator(prior, sport)
        calls = []
        def fit(rows, league):
            calls.append(len(rows))
            return fit_win_calibrator(rows, league)
        monkeypatch.setattr(generate, "fit_win_calibrator", fit)
        assert generate.calibrator(games, sport, start) == expected
        assert calls == [len(prior)]
