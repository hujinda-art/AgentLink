"""Re-score paired DeepSeek deliveries and validate the offline backpressure probe."""
from collections import Counter
import csv
import json
from pathlib import Path
from statistics import mean, median
import sys

from .common import check, encode
from .headless import ARMS, NODES, cases


def summarize(folder):
    rows=[json.loads(line) for line in (folder/"runs.jsonl").read_text(encoding="utf8").splitlines()]
    count=len(rows)//len(ARMS)
    design=list(cases(count))
    check(count>0 and [(r["batch"],r["arm"]) for r in rows]==[
        (c["batch"],arm) for c in design for arm in c["arms"]],"missing, duplicated or reordered trial")
    check(len({r["model"] for r in rows})==1 and all(r["live"] for r in rows),"mixed live/fixture")
    prompts={}
    batches=[]
    for r in rows:
        i,arm=r["batch"],r["arm"]
        check(0<r["peak"]<=r["limit"] and set(r["workers"])==set(NODES),"participants or concurrency")
        case=design[i-1]
        outcomes=[]
        for node,w in r["workers"].items():
            order=case["orders"][node]
            cap=case["table"][order["warehouse"]]
            n,rem=divmod(order["amount"],cap)
            expected=[case["version"],n+int(rem!=0),(-rem)%cap]
            prompt=w["prompt"]
            check(encode(case["table"]) in prompt and f"从{order['warehouse']}运出{order['amount']}箱" in prompt,
                  "wrong task input")
            check(prompt==prompts.setdefault((i,node),prompt),"prompt differs by arm")
            check(w["version"]==case["version"]==r["version"],"stale version")
            check(w["cache_hit"]==(arm!="serial" and i%3!=1),"unexpected cache reuse")
            try:
                answer=json.loads(w.get("output",""))["answer"]
            except (ValueError,KeyError,TypeError):
                answer=None
            passed=answer==expected and all(type(v) is int for v in answer)
            check(passed==w["correct"] and w.get("truth",expected)==expected,"invalid grade")
            outcomes.append(passed)
        ops=Counter(event[0] for event in r["events"])
        check(all(ops[k]==len(NODES) for k in ("claim","return","ack")),"lost or duplicated delivery")
        def cost(*names):
            return round(sum(ms for op,node,start,ms in r["events"] if op in names),4)
        workers=list(r["workers"].values())
        batches.append(dict(batch=i,arm=arm,elapsed_ms=r["elapsed_ms"],correct=sum(outcomes),
            peak=r["peak"],throttled=r["throttled"],hits=sum(w["cache_hit"] for w in workers),
            reads=ops["search"]+ops["read"]+ops["retrieve"],publish_ms=cost("publish","revise"),
            dispatch_ms=cost("dispatch"),claim_ms=cost("claim"),read_ms=cost("search","read","retrieve"),
            ack_ms=cost("return","ack"),sum_model_ms=round(sum(w.get("model_ms",0) for w in workers),4),
            tokens=sum(u["tokens"] for w in workers for u in w.get("usage",[]))))
    with (folder/"batches.csv").open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=list(batches[0]))
        writer.writeheader()
        writer.writerows(batches)
    reference=[r["elapsed_ms"] for r in batches if r["arm"]=="serial"]
    for arm in ARMS:
        group=[r for r in batches if r["arm"]==arm]
        times=[r["elapsed_ms"] for r in group]
        correct=sum(r["correct"] for r in group)
        print(arm,"mean",round(mean(times),2),"median",round(median(times),2),
              "saving %",round(100*(1-mean(times)/mean(reference)),2),
              "faster",sum(x<y for x,y in zip(times,reference)),
              "correct",correct,"all_pass",sum(r["correct"]==len(NODES) for r in group),
              "correct/min",round(60000*correct/sum(times),2))
        print("sums", {k:sum(r[k] for r in group) for k in ("throttled","hits","reads","tokens")})
        print("means", {k:round(mean(r[k] for r in group),3) for k in group[0] if k.endswith("_ms")})
    if not (folder/"probes.json").exists():
        return
    data=json.loads((folder/"probes.json").read_text(encoding="utf8"))
    probe=data["fallback"]
    log=probe["history"]
    check(probe["peak"]==[3,1,3] and probe["backoff_seconds"]>=.99,"bad recovery")
    check(len(log)==13 and [h["code"] for h in log].count(429)==1,"bad retry count")
    check([h["prompt"] for h in log if h["code"]==200].count(log[1]["prompt"])==1,"lost retry")
    check(all(h["active"]==1 for h in log[3:9]),"bad cooldown")
    print("injected",probe["peak"],"backoff",probe["backoff_seconds"])
    for arm in ("split","combined"):
        values=[r["ms"] for r in data["lookup"] if r["arm"]==arm]
        print(arm,len(values),"mean",round(mean(values),3),"median",round(median(values),3))


if __name__=="__main__":
    summarize(Path(sys.argv[1]))
