"""Compare inline delivery on ordinary Tree with one L3 entry on Strict Tree."""
import json
import random
import sys
from pathlib import Path
from statistics import median
from time import perf_counter

from .common import Lab, check


def trial(n, board, rounds, seed):
    readers=[f"W{x}" for x in range(n)]
    rng=random.Random(seed)
    tables=[[rng.randrange(10,40) for _ in range(128)] for _ in range(rounds)]
    with Lab("tree",[("P",w) for w in readers],lambda *a,**kw:None, inbox_capacity=32) as lab:
        h,t,ids=lab.host,lab.t,lab.ids
        h.create_tree(t["P"],[t[w] for w in readers],"star")
        writes,answers,searches=0,0,0
        refs={}
        start=perf_counter()
        if board:
            run=h.board.operator(ids["P"],1,"open",admin_id=ids["P"])
            group=h.board.operator(ids["P"],1,"create-region",run["run_id"],name="班次",
                members=list(ids.values()),deciders=[],policy_revision=run["policy_revision"])
            area=group["regions"][0]["region_id"]
            def call(w,op,**kw):
                return h.board.agent(t[w],op,dict(run_id=run["run_id"],**kw))
        for version,table in enumerate(tables,1):
            data=json.dumps(table,separators=(",",":"))
            if board:
                if version==1:
                    eid=call("P","publish",scope="region",target_id=area,section="knowledge",request_id="sheet",
                             title="当班容量",body=data)["entry_id"]
                else:
                    call("P","revise",entry_id=eid,expected_version=version-1,title="当班容量",body=data)
                writes+=len(data.encode())
            jobs={}
            for j,w in enumerate(readers):
                q=f"{version} {(13*j+version)%128} {110+j}"
                if not board:
                    q+=" "+data
                writes+=len(q.encode())
                jobs[w]=q
            tasks=lab.dispatch("P",jobs)
            for j,w in enumerate(readers):
                job=lab.claim(w,tasks[w])
                fields=job["instruction"].split()
                v,pos,amount=map(int,fields[:3])
                if board:
                    if w not in refs:
                        refs[w]=call(w,"search",scope="region",target_id=area,query="当班容量")["items"][0]["entry_id"]
                        searches+=1
                    doc=call(w,"read",entry_id=refs[w])
                    check(doc["version"]==v,"stale")
                    sheet=doc["body"]
                else:
                    sheet=fields[3]
                capacity=json.loads(sheet)[pos]
                lab.finish(w,job,str(divmod(amount,capacity)))
                result=lab.receive("P",tasks[w])
                expected=divmod(110+j,table[(13*j+version)%128])
                check(result==str(expected) and v==version,"wrong version or value")
                answers+=1
        return dict(ms=round((perf_counter()-start)*1000,3),writes=writes,correct=answers,searches=searches)


def main(path):
    rng=random.Random(42)
    with Path(path).open("x",encoding="utf8") as f:
        for n in (2,8):
            rows=[]
            for rep in range(5):
                arms=[False,True]
                rng.shuffle(arms)
                row={"readers":n,"rep":rep,"rounds":6}
                for board in arms:
                    row["l3" if board else "tree"]=trial(n,board,6,42+rep)
                rows.append(row)
                print(json.dumps(row),file=f,flush=True)
            print(n,{a:{k:median(r[a][k] for r in rows) for k in ("writes","ms")} for a in ("tree","l3")})


if __name__=="__main__":
    main(sys.argv[1])
