"""Read-only walk-forward audit for the isolated opportunity-rate-v3 role engine."""
from __future__ import annotations
import argparse, gzip, json, math, sqlite3, tempfile
from collections import defaultdict, Counter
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
    grouped=defaultdict(lambda: {"v2":[],"v3":[],"actual":[],"events":set(),"abs_diffs":[]})
    activation=Counter()
    activation_by_market_role=defaultdict(Counter)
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
            v3result={"role_metadata":{"prior_source":"pooled_3pm","fallback_reason":"pooled_3pm"}}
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
        source=v3result["role_metadata"].get("prior_source","unknown")
        reason=v3result["role_metadata"].get("fallback_reason")
        activation_by_market_role[(market,role)][source] += 1
        key=(market,role)
        grouped[key]["abs_diffs"].append(abs(v3-float(v2["projected_value"])))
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
                       "v2":a,"v3":b,
                       "mean_abs_projection_diff":sum(g["abs_diffs"])/len(g["abs_diffs"])})
    source_counts=Counter()
    reason_counts=Counter()
    for counts in activation_by_market_role.values():
        for name,n in counts.items():
            if name in {"starter_prior","bench_prior"}:
                source_counts[name] += n
            else:
                reason_counts[name] += n
    date_values=[str(g.get("date_utc",""))[:10] for g in games.values()
                 if isinstance(g,dict) and g.get("date_utc")]
    tagged_games=sum(1 for g in games.values() if isinstance(g,dict) and any(
        isinstance(p,dict) and p.get("dnp") is not True and type(p.get("starter")) is bool
        for p in g.get("players",[])))
    tagged_player_rows=sum(1 for g in games.values() if isinstance(g,dict) for p in g.get("players",[])
        if isinstance(p,dict) and p.get("dnp") is not True and type(p.get("starter")) is bool)
    coverage={"total_games":len(games),"tagged_games":tagged_games,
        "tagged_player_rows":tagged_player_rows,
        "date_min":min(date_values) if date_values else "N/A",
        "date_max":max(date_values) if date_values else "N/A"}
    evaluated=sum(source_counts.values())+sum(reason_counts.values())
    return {"rows":output,"skipped":skipped,"read_only":True,"coverage":coverage,
        "source_counts":dict(source_counts),"reason_counts":dict(reason_counts),
        "evaluated_v3_rows":evaluated,
        "activation_by_market_role":[{"market":m,"role":r,"counts":dict(c)}
            for (m,r),c in sorted(activation_by_market_role.items())]}


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--archive",type=Path,required=True); p.add_argument("--games",type=Path,required=True)
    p.add_argument("--markdown",type=Path)
    a=p.parse_args()
    report=run(a.archive,a.games)
    lines=["## opportunity-rate-v2 vs v3 — NBA point-in-time backtest","","| Market | Role | Events | Forecasts | v2 Bias | v3 Bias | v2 MAE | v3 MAE | v2 RMSE | v3 RMSE | v2 Rel % | v3 Rel % | mean |v3-v2| |","|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for r in report["rows"]:
        v2,v3=r["v2"],r["v3"]
        fmt=lambda x:"N/A" if x is None else f"{x:.2f}"
        lines.append(f'| {r["market"]} | {r["role"]} | {r["events"]} | {r["forecasts"]} | {fmt(v2[0])} | {fmt(v3[0])} | {fmt(v2[1])} | {fmt(v3[1])} | {fmt(v2[2])} | {fmt(v3[2])} | {fmt(v2[3])} | {fmt(v3[3])} | {fmt(r["mean_abs_projection_diff"])} |')
    c=report["coverage"]
    lines += ["","## Starter-tag coverage","","| NBA games | Games with ≥1 boolean starter tag | Boolean-tagged player rows | Date range |",
        "|---:|---:|---:|---|",
        f'| {c["total_games"]} | {c["tagged_games"]} | {c["tagged_player_rows"]} | {c["date_min"]} to {c["date_max"]} |',
        "","## v3 activation / fallback telemetry","",
        f'Evaluated v3 rows: **{report["evaluated_v3_rows"]}**',
        "","| Activation / fallback reason | Rows | % evaluated |","|---|---:|---:|"]
    for name,n in sorted({**report["source_counts"],**report["reason_counts"]}.items()):
        pct=100*n/report["evaluated_v3_rows"] if report["evaluated_v3_rows"] else 0
        lines.append(f"| {name} | {n} | {pct:.1f}% |")
    lines += ["","## Activation by market / actual role","","| Market | Role | starter_prior | bench_prior | Fallback / pooled |","|---|---|---:|---:|---|"]
    for row in report["activation_by_market_role"]:
        c=row["counts"]
        other=", ".join(f"{k}: {v}" for k,v in sorted(c.items()) if k not in {"starter_prior","bench_prior"}) or "—"
        lines.append(f'| {row["market"]} | {row["role"]} | {c.get("starter_prior",0)} | {c.get("bench_prior",0)} | {other} |')
    lines += ["",f'Skipped / ineligible forecast rows: {report["skipped"]}',"", "_Read-only archive access; v3 role classification and priors exclude same-date and future games._"]
    rendered="\n".join(lines)+"\n"
    print(rendered)
    if a.markdown: a.markdown.write_text(rendered)
if __name__=="__main__": main()
