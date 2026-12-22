"""Generate immutable game-outcomes shadow forecasts from ESPN schedules."""
import argparse,json,os,sqlite3
from datetime import datetime,timedelta,timezone
from pathlib import Path
if __package__:
 from .backfill_espn import BASE,SPORTS,get
else:
 from backfill_espn import BASE,SPORTS,get
from betting_model.game_features import normalize_games,build_game_features,build_matchup_features
from betting_model.game_outcomes import MODEL_VERSION,fit_win_calibrator,project_game
from betting_model.game_outcomes_archive import archive_forecast

def history(root,sport):
 p=Path(root)/sport/"games.json"
 return normalize_games(json.loads(p.read_text())) if p.is_file() else []
def schedule(sport,day,days,fetcher=get):
 out={}
 for i in range(days+1):
  d=day+timedelta(days=i)
  for e in fetcher(BASE+SPORTS[sport]+f"/scoreboard?dates={d:%Y%m%d}&limit=500").get("events",[]):
   if e.get("id"):out[str(e["id"])]=e
 return list(out.values())
def matchup(e):
 try:
  c=e["competitions"][0]["competitors"];h=next(x for x in c if x.get("homeAway")=="home");a=next(x for x in c if x.get("homeAway")=="away")
  if e.get("status",{}).get("type",{}).get("completed"):return None
  return {"event_id":str(e["id"]),"home_team":h["team"].get("abbreviation") or h["team"]["displayName"],"away_team":a["team"].get("abbreviation") or a["team"]["displayName"],"scheduled_start_utc":e["date"],"season_year":(e.get("season") or {}).get("year")}
 except (KeyError,StopIteration,TypeError):return None
def calibrator(games,sport,start):
 prior=[]
 for f in build_game_features(games,sport):
  try:t=datetime.fromisoformat(str(f.get("scheduled_start_utc") or f["date"]).replace("Z","+00:00"))
  except ValueError:continue
  if t.tzinfo is None or t>=start:continue
  # Calibration affects win probability, not the rounded projected margin.
  # The training set only stores margins and outcomes. Fitting a logistic
  # model for every historical game throws away all of those intermediate
  # fits and makes every pregame refresh unnecessarily expensive.
  p=project_game(f);prior.append({"projected_margin":p["projected_margin"],"home_win":f["actual_margin"]>0})
 return fit_win_calibrator(prior,sport)
def generate(data_root,archive,run_id="local",days_ahead=7,now=None,fetcher=get):
 now=now or datetime.now(timezone.utc)
 if now.tzinfo is None:raise ValueError("now must be timezone-aware")
 today=now.astimezone(timezone.utc).date()
 out={"run_id":str(run_id),"generated_at":now.isoformat(),"model_version":MODEL_VERSION,"source":"ESPN scoreboard + historical-data games.json","external_odds_calls":0,"sports":{},"forecasts":[]}
 for sport in ("nba","nfl"):
  games=history(data_root,sport);counts={"scheduled":0,"archived":0,"skipped_existing":0,"skipped_invalid":0}
  for e in schedule(sport,today,days_ahead,fetcher):
   m=matchup(e)
   if not m:continue
   try:
    start=datetime.fromisoformat(m["scheduled_start_utc"].replace("Z","+00:00"))
    if start.tzinfo is None or start<=now:continue
    counts["scheduled"]+=1
    # Forecasts are immutable snapshots: append one per daily run, even when
    # this event already has earlier game-outcomes-v1 forecasts.
    # Strict date cutoff avoids using same-day box scores of uncertain kickoff order.
    prior=[]
    for g in games:
     raw=g.get("date_utc") or g.get("date") or g.get("start")
     try:t=datetime.fromisoformat(str(raw).replace("Z","+00:00"))
     except ValueError:continue
     if t.tzinfo is not None and t.date()<start.date():prior.append(g)
    f=build_matchup_features(prior,sport,home_team=m["home_team"],away_team=m["away_team"],scheduled_start_utc=m["scheduled_start_utc"],event_id=m["event_id"],season_year=m["season_year"])
    p=project_game(f,calibrator=calibrator(prior,sport,start))
    row={**p,"forecast_timestamp":now.isoformat(),"input_cutoff_timestamp":now.isoformat(),"source":"ESPN scoreboard + historical-data games.json","warnings":["Same-day historical results excluded from pregame features."]}
    if sport=="nfl":row["neutral_site"]=e["competitions"][0].get("neutralSite") is True
    saved=archive_forecast(row,archive)
    if not saved.get("ok"):counts["skipped_invalid"]+=1;continue
    counts["archived"]+=1;out["forecasts"].append({k:p[k] for k in ("sport","event_id","home_team","away_team","scheduled_start_utc","projected_home_score","projected_away_score","projected_margin","fair_home_spread","projected_total","home_win_prob","away_win_prob","fair_home_ml","fair_away_ml","model_version")})
   except (KeyError,TypeError,ValueError,sqlite3.Error):counts["skipped_invalid"]+=1
  out["sports"][sport]=counts
 out["forecasts"].sort(key=lambda x:(x["scheduled_start_utc"],x["sport"],x["event_id"]))
 return out
def main(argv=None):
 p=argparse.ArgumentParser(description=__doc__);p.add_argument("--data-root",type=Path,required=True);p.add_argument("--archive",type=Path,required=True);p.add_argument("--out",type=Path,required=True);p.add_argument("--run-id",default=os.getenv("RUN_ID","local"));p.add_argument("--days-ahead",type=int,default=7);a=p.parse_args(argv)
 if not 0<=a.days_ahead<=14:p.error("--days-ahead must be 0..14")
 r=generate(a.data_root,a.archive,a.run_id,a.days_ahead);a.out.parent.mkdir(parents=True,exist_ok=True);a.out.write_text(json.dumps(r,indent=2)+"\n");print(json.dumps({k:v for k,v in r.items() if k!="forecasts"},indent=2));return 0
if __name__=="__main__":raise SystemExit(main())
