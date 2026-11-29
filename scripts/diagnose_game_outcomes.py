"""Read-only game-outcomes archive metrics and slate preview."""
import argparse,math,sqlite3
from pathlib import Path
def metrics(rows):
 if not rows:return {"graded_games":0,"margin_mae":None,"margin_rmse":None,"total_mae":None,"total_rmse":None,"winner_accuracy_pct":None,"brier_score":None,"log_loss":None,"calibration":[]}
 me=[r["actual_margin"]-r["projected_margin"] for r in rows];te=[r["actual_total"]-r["projected_total"] for r in rows];ps=[r["home_win_prob"] for r in rows];ys=[int(r["actual_margin"]>0) for r in rows];n=len(rows)
 fav=[max(p,1-p) for p in ps];win=[int((p>=.5)==bool(y)) for p,y in zip(ps,ys)];cal=[]
 for lo,hi,label in ((.5,.6,"50-60%"),(.6,.7,"60-70%"),(.7,.8,"70-80%"),(.8,1.00001,"80%+")):
  z=[(p,w) for p,w in zip(fav,win) if lo<=p<hi];cal.append({"bucket":label,"games":len(z),"predicted_pct":100*sum(p for p,w in z)/len(z) if z else None,"actual_pct":100*sum(w for p,w in z)/len(z) if z else None})
 return {"graded_games":n,"margin_mae":sum(abs(x) for x in me)/n,"margin_rmse":math.sqrt(sum(x*x for x in me)/n),"total_mae":sum(abs(x) for x in te)/n,"total_rmse":math.sqrt(sum(x*x for x in te)/n),"winner_accuracy_pct":100*sum((p>=.5)==bool(y) for p,y in zip(ps,ys))/n,"brier_score":sum((p-y)**2 for p,y in zip(ps,ys))/n,"log_loss":-sum(y*math.log(max(1e-15,min(1-1e-15,p)))+(1-y)*math.log(max(1e-15,min(1-1e-15,1-p))) for p,y in zip(ps,ys))/n,"calibration":cal}
def build_report(path):
 with sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro",uri=True) as c:
  c.row_factory=sqlite3.Row;out={}
  for sport in ("nba","nfl"):
   r=c.execute("""SELECT f.projected_margin,f.projected_total,f.home_win_prob,g.actual_margin,g.actual_total FROM game_forecasts f JOIN game_results g ON g.sport=f.sport AND g.event_id=f.event_id WHERE f.sport=? AND g.status='final' AND NOT EXISTS(SELECT 1 FROM game_results n WHERE n.supersedes_result_id=g.result_id)""",(sport,)).fetchall()
   u=c.execute("""SELECT f.scheduled_start_utc,f.home_team,f.away_team,f.fair_home_spread,f.fair_home_ml,f.fair_away_ml,f.projected_total FROM game_forecasts f WHERE f.sport=? AND NOT EXISTS(SELECT 1 FROM game_results g WHERE g.sport=f.sport AND g.event_id=f.event_id AND g.status='final') ORDER BY f.scheduled_start_utc,f.forecast_timestamp DESC""",(sport,)).fetchall()
   seen=set();preview=[]
   for x in u:
    k=(x["scheduled_start_utc"],x["home_team"],x["away_team"])
    if k in seen:continue
    seen.add(k);preview.append({"matchup":f'{x["away_team"]} @ {x["home_team"]}',"start":x["scheduled_start_utc"],"spread":x["fair_home_spread"],"home_ml":x["fair_home_ml"],"away_ml":x["fair_away_ml"],"total":x["projected_total"]})
   out[sport]={"metrics":metrics([dict(x) for x in r]),"upcoming":preview[:12]}
 return {"sports":out}
def fmt(v,d=2,s=""):return "—" if v is None else f"{v:.{d}f}{s}"
def render_markdown(report):
 out=["## Game Outcomes v1 — Read-only Diagnostic","","_Archive opened read-only. No odds API calls or writes._",""]
 for sport in ("nba","nfl"):
  d=report["sports"][sport];m=d["metrics"]
  out += [f"### {sport.upper()}","","| Metric | Value |","|:--|--:|",f'| Graded games | {m["graded_games"]} |',f'| Margin MAE / RMSE | {fmt(m["margin_mae"])} / {fmt(m["margin_rmse"])} |',f'| Total MAE / RMSE | {fmt(m["total_mae"])} / {fmt(m["total_rmse"])} |',f'| Straight-Up Winner Accuracy | {fmt(m["winner_accuracy_pct"],2,"%")} |',f'| Brier Score | {fmt(m["brier_score"],4)} |',f'| Log Loss | {fmt(m["log_loss"],4)} |',"","| Favorite bucket | Games | Predicted | Actual win % |","|:--|--:|--:|--:|"]
  for b in m["calibration"]:out.append(f'| {b["bucket"]} | {b["games"]} | {fmt(b["predicted_pct"],1,"%")} | {fmt(b["actual_pct"],1,"%")} |')
  out += ["","#### Latest upcoming slate","","| Matchup | Fair Spread (home) | Fair ML (home / away) | Fair Total |","|:--|--:|--:|--:|"]
  if not d["upcoming"]:out.append("| No upcoming snapshots | — | — | — |")
  for x in d["upcoming"]:out.append(f'| {x["matchup"]} | {x["spread"]:+.1f} | {x["home_ml"]:+d} / {x["away_ml"]:+d} | {x["total"]:.1f} |')
  out.append("")
 return "\n".join(out)
def main(argv=None):
 p=argparse.ArgumentParser(description=__doc__);p.add_argument("--archive",required=True);p.add_argument("--out");a=p.parse_args(argv);md=render_markdown(build_report(a.archive));print(md)
 if a.out:Path(a.out).parent.mkdir(parents=True,exist_ok=True);Path(a.out).write_text(md+"\n")
 return 0
if __name__=="__main__":raise SystemExit(main())
