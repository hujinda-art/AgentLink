"""Summarize paired pilots from numeric JSONL logs. No network access."""
import argparse
import json
import math
import random
import statistics
from pathlib import Path

ARMS="ABCDE"


def percentile(values, q):
    data=sorted(values)
    return data[round((len(data)-1)*q)]


def analyze(rows, repeats=3000):
    pairs={}
    groups={}
    for r in rows:
        key=r["case"]
        if r["group"] in pairs.setdefault(key,{}):
            raise ValueError("duplicate case and arm")
        groups.setdefault(r["kind"],set()).add(key)
        calls=r["calls"]
        if not calls or any(c.get("tokens") is None for c in calls):
            raise ValueError("pilot needs measured token counts")
        pairs[key][r["group"]]=dict(passed=int(r["passed"]),elapsed=r["elapsed"],
            tokens=sum(c["tokens"] for c in calls),calls=len(calls),errors=int("error" in r),
            shared=int(r["shared"]))
    if (not pairs or any(set(batch)!=set(ARMS) for batch in pairs.values())
            or len({(r["model"],r["seed"],r.get("count",6)) for r in rows})!=1):
        raise ValueError("expected complete pairs and one configuration")
    summary={}
    for arm in ARMS:
        batch=[p[arm] for p in pairs.values()]
        seconds=[r["elapsed"] for r in batch]
        summary[arm]=dict(n=len(batch),median=round(statistics.median(seconds),3),
            p95=percentile(seconds,.95),
            successes=sorted(k for k,p in pairs.items() if p[arm]["passed"]),
            **{k:sum(r[k] for r in batch) for k in ("passed","tokens","calls","errors","shared")})
    def contrast(x,y,keys):
        def total(arm,k):
            return sum(pairs[i][arm][k] for i in keys)
        return [(total(x,"passed")-total(y,"passed"))*100/len(keys),
                total(x,"elapsed")/total(y,"elapsed"), total(x,"tokens")/total(y,"tokens")]
    rng=random.Random(42)
    strata=[sorted(g) for _,g in sorted(groups.items())]
    samples=[[i for g in strata for i in rng.choices(g,k=len(g))] for _ in range(repeats)]
    differences={}
    for x,y in ("CB","EC","DC","ED","BA"):
        stats=contrast(x,y,pairs)
        dist=[contrast(x,y,s) for s in samples]
        gains=sum(p[x]["passed"]>p[y]["passed"] for p in pairs.values())
        losses=sum(p[x]["passed"]<p[y]["passed"] for p in pairs.values())
        n=gains+losses
        pvalue=min(1,2*sum(math.comb(n,i) for i in range(min(gains,losses)+1))/2**n)
        result=dict(gains=gains,losses=losses,p=pvalue)
        for i,k in enumerate(("points","time_ratio","token_ratio")):
            values=[d[i] for d in dist]
            result[k]=[round(v,3) for v in [stats[i],percentile(values,.025),percentile(values,.975)]]
        differences[x+y]=result
    first,second=sorted(("CB","EC"),key=lambda k:differences[k]["p"])
    differences[first]["holm"]=min(1,2*differences[first]["p"])
    differences[second]["holm"]=max(differences[first]["holm"],differences[second]["p"])
    return dict(model=rows[0]["model"],seed=rows[0]["seed"],arms=summary,paired=differences)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("log",type=Path)
    args=parser.parse_args()
    print(json.dumps(analyze([json.loads(r) for r in args.log.read_text(encoding="utf8").splitlines()])))
