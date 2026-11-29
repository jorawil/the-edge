"""Grade game-outcomes forecasts from completed ESPN score archives."""
import argparse,json,math
from datetime import datetime,timezone
from pathlib import Path
from betting_model.game_outcomes_archive import connect,attach_game_result
def games(root,sport):
 p=Path(root)/sport/"games.json"
 if not p.is_file():return {}
 x=json.loads(p.read_text());g=x.get("games",{}) if isinstance(x,dict) else {};return g if isinstance(g,dict) else {}
def scores(g):
 s=g.get("scores");h=str(g.get("home") or "")
 if not isinstance(s,dict) or h not in s or len(s)!=2:return None
 a=next((k for k in s if str(k)!=h),None)
 try:return float(s[h]),float(s[a])
 except (TypeError,ValueError):return None
def metrics(rows):
 if not rows:return {"graded_games":0,"margin_mae":None,"margin_rmse":None,"total_mae":None,"total_rmse":None,"winner_accuracy_pct":None,"brier_score":None,"log_loss":None}
 me=[r["actual_margin"]-r["projected_margin"] for r in rows];te=[r["actual_total"]-r["projected_total"] for r in rows];n=len(rows);correct=brier=loss=0
 for r in rows:
  y=int(r["actual_margin"]>0);p=min(1-1e-15,max(1e-15,r["home_win_prob"]));correct+=int((p>=.5)==bool(y));brier+=(p-y)**2;loss-=y*math.log(p)+(1-y)*math.log(1-p)
 return {"graded_games":n,"margin_mae":sum(abs(x) for x in me)/n,"margin_rmse":math.sqrt(sum(x*x for x in me)/n),"total_mae":sum(abs(x) for x in te)/n,"total_rmse":math.sqrt(sum(x*x for x in te)/n),"winner_accuracy_pct":100*correct/n,"brier_score":brier/n,"log_loss":loss/n}
def grade(data_root,archive,run_id="local",now=None):
 now=now or datetime.now(timezone.utc);added={}
 for sport in ("nba","nfl"):
  src=games(data_root,sport);added[sport]=0
  with connect(archive) as c:pending=c.execute("""SELECT f.event_id,f.home_team,f.away_team FROM game_forecasts f WHERE f.sport=? AND NOT EXISTS(SELECT 1 FROM game_results r WHERE r.sport=f.sport AND r.event_id=f.event_id AND r.status='final') GROUP BY f.event_id,f.home_team,f.away_team""",(sport,)).fetchall()
  for f in pending:
   g=src.get(str(f["event_id"]))
   if not isinstance(g,dict) or not any(k in str(g.get("status","")).lower() for k in ("final","complete")):continue
   sc=scores(g)
   if sc is None:continue
   r=attach_game_result({"sport":sport,"event_id":str(f["event_id"]),"home_team":f["home_team"],"away_team":f["away_team"],"actual_home_score":sc[0],"actual_away_score":sc[1],"status":"final","result_source":g.get("source") or "historical-data games.json","retrieved_at":g.get("retrieved_at") or now.isoformat()},archive)
   if r.get("ok"):added[sport]+=1
 stats={}
 with connect(archive) as c:
  for sport in ("nba","nfl"):
   rows=c.execute("""SELECT f.projected_margin,f.projected_total,f.home_win_prob,r.actual_margin,r.actual_total FROM game_forecasts f JOIN game_results r ON r.sport=f.sport AND r.event_id=f.event_id WHERE f.sport=? AND r.status='final' AND NOT EXISTS(SELECT 1 FROM game_results n WHERE n.supersedes_result_id=r.result_id)""",(sport,)).fetchall()
   stats[sport]={"newly_graded":added[sport],"cumulative":metrics([dict(x) for x in rows])}
 return {"run_id":str(run_id),"graded_at":now.isoformat(),"newly_graded_total":sum(added.values()),"sports":stats}
def main(argv=None):
 p=argparse.ArgumentParser(description=__doc__);p.add_argument("--data-root",type=Path,required=True);p.add_argument("--archive",type=Path,required=True);p.add_argument("--out",type=Path,required=True);p.add_argument("--run-id",default="local");a=p.parse_args(argv);r=grade(a.data_root,a.archive,a.run_id);a.out.parent.mkdir(parents=True,exist_ok=True);a.out.write_text(json.dumps(r,indent=2)+"\n");print(json.dumps(r,indent=2));return 0
if __name__=="__main__":raise SystemExit(main())
