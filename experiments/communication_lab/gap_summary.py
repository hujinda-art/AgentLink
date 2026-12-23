"""Validate paired logs, including independent capacity and delivery checks."""
import csv
import json
import math
import sys
from pathlib import Path
from statistics import median

from .common import check
from .information_gap import PHASES


def summarize(folder):
    folder = Path(folder)
    def load(name):
        return [json.loads(line) for line in (folder/name).read_text(encoding="utf8").splitlines()]
    cases = {c["id"]:c for c in load("cases.jsonl")}
    rows = load("runs.jsonl")
    keys = {(r["id"],r["arm"]) for r in rows}
    check(len(rows)==len(keys)==2*len(cases),"missing or duplicate arms")
    check(keys=={(i,a) for i in cases for a in ("strict","tree")},"unpaired logs")
    columns=["ms","matcher_ms","copies","blocked"]+PHASES
    with (folder/"timing.csv").open("w",encoding="utf-8-sig",newline="") as f:
        out=csv.writer(f)
        out.writerow(["id","arm","ok",*columns])
        for r in rows:
            c=cases[r["id"]]
            if r.get("ok"):
                check(r["ms"]+0.01>=sum(r["phases"].values()),"overlapping phases")
                check(abs(sum(x[2] for x in r["events"])-sum(r["phases"].values()))<0.02,"missing event")
                check(r.get("matcher_ms",0)<=r["phases"]["matching"],"invalid timer")
                check(set(c["amounts"])==set(r["answers"]),"missing reader")
                for who,amount in c["amounts"].items():
                    v,n,extra=r["answers"][who]
                    check(v==len(c["sheets"]),"superseded")
                    effective=c["sheets"][v-1][c["columns"][who]]*(100-c["loss"])//100
                    check(0<=extra<effective and n*effective-extra==amount,"invalid load plan")
                if c["family"]=="D" and r["arm"]=="strict":
                    check(r["blocked"]==2,"private source exposed")
            values=r | r.get("phases",{})
            out.writerow([r["id"],r["arm"],r["ok"],*[values.get(k,"") for k in columns]])
    for family in ["A","B","C","D","all"]:
        for mode in ("tree","strict"):
            group=[r for r in rows if r["arm"]==mode and family in (cases[r["id"]]["family"],"all")]
            valid=[r for r in group if r["ok"]]
            times=sorted(r["ms"] for r in valid)
            if not times:
                print(family,mode,"no successful rows")
                continue
            print(family,mode,len(valid),len(group),"median",round(median(times),2),
                  "p95",round(times[math.ceil(.95*len(times))-1],2),
                  "copies",sum(r["copies"] for r in valid),"blocked",sum(r["blocked"] for r in valid))
            print("phase medians",*[f"{k}={median((r|r['phases'])[k] for r in valid):.3f}"
                                    for k in PHASES+["matcher_ms"] if all(k in (r|r["phases"]) for r in valid)])
        pairs={}
        for r in rows:
            if r["ok"] and family in (cases[r["id"]]["family"],"all"):
                pairs.setdefault(r["id"],{})[r["arm"]]=r["ms"]
        delta=[v["strict"]-v["tree"] for v in pairs.values() if len(v)==2]
        if delta:
            print(family,"paired median delta",round(median(delta),2),
                  "strict faster",sum(x<0 for x in delta),"/",len(delta))


if __name__=="__main__":
    summarize(sys.argv[1])
