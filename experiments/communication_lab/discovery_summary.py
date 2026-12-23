"""Offline audit. Reconstruct source truth without trusting the generated answer keys."""
import csv
import json
import math
from pathlib import Path
import re
import statistics
import sys
from collections import Counter

ORDER={"A":["专项额度"],"B":["账面存量","冻结量","到货量","每车箱数","路线趟数"],
       "C":["最低需求","每车箱数","路线趟数"],"D":["最低需求","每车箱数","路线趟数"]}
AUTHORITY={"快报":1,"部门通知":2,"执行令":3}


def require(test,message):
    if not test:
        raise ValueError(message)


def value(kind,x):
    if kind=="A":
        return x[0]
    if kind=="B":
        return min(x[0]+x[2]-x[1], x[3]*x[4])
    return max(x[0]-x[1]*x[2],0)


def truth(c,updated):
    all_docs={}
    best={}
    kind=c["id"][0]
    for source in [c["docs"],c["extra"] if updated else {}]:
        for group in source.values():
            for key,text,amount in group:
                require(key not in all_docs,"duplicate evidence ID")
                all_docs[key]=[key,text,amount]
                match=re.fullmatch(r"本区本批 \S+ (\S+) (快报|部门通知|执行令) v(\d+) 生效",text)
                if match:
                    field,authority,version=match.groups()
                    rank=(AUTHORITY[authority],int(version))
                    if field not in best or best[field][0]<rank:
                        best[field]=(rank,[key])
                    elif rank==best[field][0]:
                        best[field][1].append(key)
    selected=[]
    for field in ORDER[kind]:
        candidates=best[field][1]
        require(len(candidates)==1,"ambiguous "+c["id"])
        selected.extend(candidates)
    require(selected==c["truth" if updated else "initial"],"bad generated key")
    return selected, value(kind,[all_docs[k][2] for k in selected]), all_docs


def audit(case,row):
    kind=case["id"][0]
    keys,answer,docs=truth(case,True)
    original,_,_=truth(case,False)
    final=row.get("final",{})
    picked=final.get("ids",[])
    available=final.get("available",[])
    require(set(picked)<=set(available)<=docs.keys(),"invalid evidence reference")
    if picked:
        require([docs[i] for i in picked]==final["selected"],"record modified")
    recomputed=value(kind,[docs[i][2] for i in picked]) if len(picked)==len(keys) else None
    require(final.get("result")==recomputed,"invalid calculator")
    calls=[e for e in row["events"] if "output" in e]
    events=Counter(e["op"] for e in row["events"])
    later=False
    for event in calls:
        inputs=event["input"]
        if event["op"]=="plan" and inputs.get("previous"):
            later=True
        node=event["node"]
        if "local" in inputs:
            source=case["docs"][node]+(case["extra"].get(node,[]) if later else [])
            require(inputs["local"]==source,"wrong local knowledge")
        if "records" in inputs:
            for record in inputs["records"]:
                require(record==docs[record[0]],"fabricated document")
                require(later or record not in sum(case["extra"].values(),[]),"premature revision")
    if "error" not in row:
        require(calls[-1]["op"]=="decide","missing root decision")
        require({e[0] for e in calls[-1]["input"]["records"]}==set(available),"wrong root pool")
    if row["arm"]=="tree":
        require(not events["publish"] and not events["request-help"] and not events["retrieve"],"arm leakage")
    # Reconstruct the ordinary return path in the last phase of this same run.
    ordinary=set()
    for event in calls:
        if event["op"]=="plan":
            plan=event["input"]
            ordinary={d[0] for d in plan["local"]+(plan.get("previous") or {}).get("selected",[])}
        if event["op"]=="review":
            local_ids={d[0] for d in event["input"]["records"]}
            try:
                output=json.loads(event["output"])
            except ValueError:
                output={}
            ids=output.get("ids") if isinstance(output,dict) else None
            if isinstance(ids,list):
                ordinary.update(list(dict.fromkeys(i for i in ids if type(i) is int and i in local_ids))[:5])
    extra_gold=len((set(available)-ordinary)&set(keys))
    missing=sorted(set(keys)-set(available))
    exact=picked==keys and recomputed==answer and "error" not in row
    failed="infra" if "error" in row else "missing" if missing else "selection" if not exact else "ok"
    return dict(id=case["id"],arm=row["arm"],correct=int(exact),numeric=int(recomputed==answer),
                initial=int(row.get("first",{}).get("ids")==original),expected=answer,answer=recomputed,
                oracle=" ".join(map(str,keys)),picked=" ".join(map(str,picked)),
                extra_gold=extra_gold,found=len(keys)-len(missing),needed=len(keys),reason=failed,
                seconds=row["seconds"],calls=len(calls),tokens=sum(e["tokens"] for e in calls),
                help=events["request-help"],respond=events["respond"],answered=events["answer"],
                publish=events["publish"],retrieve=events["retrieve"],
                model_seconds=round(sum(e["ms"] for e in calls)/1000,3),
                plan_ms=round(sum(e["ms"] for e in calls if e["op"]=="plan"),1),
                local_ms=round(sum(e["ms"] for e in calls if e["op"] in ("select","respond")),1),
                review_ms=round(sum(e["ms"] for e in calls if e["op"]=="review"),1),
                final_ms=round(sum(e["ms"] for e in calls if e["op"]=="decide"),1),
                board_ms=round(sum(e["ms"] for e in row["events"] if "output" not in e),1))


def summarize(path):
    def load(name):
        return list(map(json.loads,(path/name).read_text(encoding="utf8").splitlines()))
    cases={c["id"]:c for c in load("cases.jsonl")}
    rows=[]
    for r in load("runs.jsonl"):
        result=audit(cases[r["id"]],r)
        # Reading the answer after respond-help distinguishes an answer from a decline.
        actions=[e["op"] for e in r["events"]]
        result["answered"]=sum(x=="respond-help" and y=="read" and z=="close-help"
                               for x,y,z in zip(actions,actions[1:],actions[2:]))
        rows.append(result)
    indexed={(x["id"],x["arm"]):x for x in rows}
    require(len(indexed)==len(rows)==2*len(cases),"incomplete or duplicate pairs")
    with (path/"scores.csv").open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(sorted(rows,key=lambda x:(x["id"],x["arm"])))
    for kind in "ABCD*":
        ids=[i for i in cases if kind=="*" or i[0]==kind]
        for arm in ["tree","strict"]:
            g=[indexed[i,arm] for i in ids]
            totals={k:sum(x[k] for x in g) for k in
                    ("correct","numeric","extra_gold","found","needed","help","respond","answered","publish","retrieve",
                     "calls","tokens","initial")}
            times={k:round(statistics.mean(x[k] for x in g),2)
                   for k in ("seconds","plan_ms","local_ms","review_ms","final_ms","board_ms")}
            print(kind,arm,totals,times,dict(Counter(x["reason"] for x in g)))
    wins=[i for i in cases if indexed[i,"strict"]["correct"]>indexed[i,"tree"]["correct"]]
    losses=[i for i in cases if indexed[i,"strict"]["correct"]<indexed[i,"tree"]["correct"]]
    n=len(wins)+len(losses)
    prob=min(1,2*sum(math.comb(n,k) for k in range(min(len(wins),len(losses))+1))/(2**n))
    print("strict wins",wins,"losses",losses,"paired exact two-sided p",prob)


if __name__=="__main__":
    summarize(Path(sys.argv[1]))
