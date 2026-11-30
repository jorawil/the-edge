"""Read-only walk-forward audit for the isolated opportunity-rate-v3 role engine."""
from __future__ import annotations
import argparse, gzip, json, math, sqlite3, tempfile
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote

from betting_model.features import build_player_history, build_league_efficiency_prior, _market_values
from betting_model.opportunity_rate_v3 import project_opportunity_rate_v3
from betting_model.projection_engine import project_nba

SELECTIONS = {"PTS": (5,20,5.0), "REB": (5,20,20.0), "AST": (5,20,0.0), "PRA": (5,20,5.0), "3PM": (20,20,0.0)}


def _rows(path):
    uri=f"file:{quote(str(Path(path).resolve()))}?mode=ro"
    conn=sqlite3.connect(uri, uri=True); conn.row_factory=sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("""
          WITH active AS (SELECT r.* FROM forecast_results r WHERE r.game_status='final'
            AND r.actual_stat IS NOT NULL AND NOT EXISTS
            (SELECT 1 FROM forecast_results n WHERE n.supersedes_result_id=r.result_id)),
          ranked AS (SELECT s.*, a.actual_stat, ROW_NUMBER() OVER
            (PARTITION BY s.event_id,s.player_id,s.market,s.model_version
             ORDER BY s.projection_at DESC,s.archived_at DESC) rn
            FROM forecast_snapshots s JOIN active a USING(snapshot_id)
            WHERE lower(s.sport)='nba')
          SELECT * FROM ranked WHERE rn=1
        """)]
    finally: conn.close()


def run(archive, games_path):
    games=json.loads(Path(games_path).read_text())["games"]
    forecasts=_rows(archive)
    by_key={(r["event_id"],r["player_id"],r["market"]):{} for r in forecasts}
    for row in forecasts: by_key[(row["event_id"],row["player_id"],row["market"])][row["model_version"]]=row
    grouped=defaultdict(lambda: {"v2":[],"v3":[],"actual":[],"events":set()})
    skipped=0
    for (event_id,pid,market), versions in by_key.items():
        v2=next((v for k,v in versions.items()
                 if str(k).startswith("opportunity-rate-v2:")
                 or (market == "3PM" and str(k).startswith("rolling-mean-v1:"))),None)
        if not v2: continue
        game=games.get(str(event_id))
        if not isinstance(game,dict): skipped+=1; continue
        players=[p for p in game.get("players",[]) if isinstance(p,dict) and str(p.get("athlete_id"))==str(pid) and p.get("dnp") is not True]
        if not players: skipped+=1; continue
        tags=[p.get("starter") for p in players]
        if not tags or any(type(t) is not bool for t in tags) or len(set(tags))!=1: skipped+=1; continue
        actual,_=_market_values("nba",market,players)
        if actual is None or not math.isclose(float(actual),float(v2["actual_stat"]),abs_tol=1e-9): skipped+=1; continue
        role="Starter" if tags[0] else "Bench"
        start=game.get("date_utc") or v2.get("event_start")
        if not start: skipped+=1; continue
        if market=="3PM":
            v3=float(v2["projected_value"])
        else:
            opp_window,eff_window,k=SELECTIONS[market]
            hist=build_player_history(games,sport="nba",player_id=str(pid),market=market,before_event_time=start)["history"]
            if len(hist)<3: skipped+=1; continue
            league=build_league_efficiency_prior(games,sport="nba",market=market,before_event_time=start)["prior_efficiency"]
            v3result=project_opportunity_rate_v3(market,hist[-eff_window:],hist[-opp_window:],
                games=games,player_id=str(pid),before_event_time=start,
                pooled_prior_efficiency=league,shrinkage_strength=k)
            if not v3result.get("ok"): skipped+=1; continue
            v3=float(v3result["projected_value"])
        key=(market,role)
        grouped[key]["v2"].append(float(actual)-float(v2["projected_value"]))
        grouped[key]["v3"].append(float(actual)-v3)
        grouped[key]["actual"].append(float(actual)); grouped[key]["events"].add(str(event_id))
    output=[]
    for (market,role),g in sorted(grouped.items()):
        def metrics(errors):
            mae=sum(abs(e) for e in errors)/len(errors); rmse=math.sqrt(sum(e*e for e in errors)/len(errors))
            mean=sum(g["actual"])/len(g["actual"])
            return (sum(errors)/len(errors),mae,rmse,(mae/mean*100 if mean else None))
        a,b=metrics(g["v2"]),metrics(g["v3"])
        output.append({"market":market,"role":role,"events":len(g["events"]),"forecasts":len(g["actual"]),
                       "v2":a,"v3":b})
    return {"rows":output,"skipped":skipped,"read_only":True}


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--archive",type=Path,required=True); p.add_argument("--games",type=Path,required=True)
    p.add_argument("--markdown",type=Path)
    a=p.parse_args()
    report=run(a.archive,a.games)
    lines=["## opportunity-rate-v2 vs v3 — NBA point-in-time backtest","","| Market | Role | Events | Forecasts | v2 Bias | v3 Bias | v2 MAE | v3 MAE | v2 RMSE | v3 RMSE | v2 Rel % | v3 Rel % |","|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for r in report["rows"]:
        v2,v3=r["v2"],r["v3"]
        fmt=lambda x:"N/A" if x is None else f"{x:.2f}"
        lines.append(f'| {r["market"]} | {r["role"]} | {r["events"]} | {r["forecasts"]} | {fmt(v2[0])} | {fmt(v3[0])} | {fmt(v2[1])} | {fmt(v3[1])} | {fmt(v2[2])} | {fmt(v3[2])} | {fmt(v2[3])} | {fmt(v3[3])} |')
    lines += ["",f'Skipped / ineligible forecast rows: {report["skipped"]}',"", "_Read-only archive access; only games strictly before each target date inform v3._"]
    rendered="\n".join(lines)+"\n"
    print(rendered)
    if a.markdown: a.markdown.write_text(rendered)
if __name__=="__main__": main()
