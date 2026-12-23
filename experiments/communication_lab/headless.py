"""Paired, isolated Strict runs with real model workers, no desktop sessions."""
import argparse
from concurrent.futures import ProcessPoolExecutor
import json
import os
from pathlib import Path
import random
from time import monotonic, perf_counter, sleep
from urllib.error import HTTPError

from agent_harness.config import load_env
from agent_harness.model import Model
from agent_sessions.pipeline import BoardReader, InferencePipeline, Throttled
from .benefit import predict, grade
from .common import Lab, encode, check, stage


NODES = "BCDE"
ARMS = ("serial","pipeline","parallel")


def warm():
    sleep(.12)
    return os.getpid()


def infer(payload, deadline):
    prompt, live = payload
    usage = []
    start = perf_counter()
    if live:
        try:
            answer = predict(Model(), "你是独立的物资核算员", prompt, deadline, usage, None)
        except HTTPError as e:
            with e:
                if e.code == 429:
                    return Throttled.from_header(e.headers.get("Retry-After"))
                return dict(error=f"HTTP {e.code}")
        except (OSError,ValueError,KeyError,IndexError) as e:
            return dict(error=type(e).__name__)
    else:
        sleep(.04)
        answer = '{"answer":[]}'
    return dict(answer=answer,usage=usage,pid=os.getpid(),started=start,ended=perf_counter())


def cases(count):
    rng = random.Random(724)
    for i in range(count):
        if i%3==0:
            table = {f"仓{n}":rng.randrange(14,60) for n in range(1,13)}
        yield dict(batch=i+1,version=i//3+1,table=table,
                   orders={k:dict(warehouse=f"仓{rng.randrange(1,13)}",amount=rng.randrange(110,450))
                           for k in NODES},arms=rng.sample(ARMS,3))


class Stream:
    def __init__(self, lab, pool, arm, limit, live):
        self.arm, self.live, self.lab = arm,live,lab
        self.scheduler = InferencePipeline(pool,limit if arm=="parallel" else 1)
        h,t,ids = lab.host,lab.t,lab.ids
        h.create_tree(t["A"],[t[k] for k in NODES],"star")
        opt = h.board.operator(ids["A"],1,"open",admin_id=ids["A"])
        self.rid = opt["run_id"]
        cfg = h.board.operator(ids["A"],1,"create-region",self.rid,policy_revision=opt["policy_revision"],
                               name="班次",members=list(ids.values()),deciders=[])
        self.area = cfg["regions"][0]["region_id"]
        self.readers = {k:BoardReader(lambda data,k=k:self.req(k,"retrieve",**data)) for k in NODES}

    def timed(self, phase, node, fn, *args, **kw):
        start = perf_counter()
        result = fn(*args,**kw)
        self.events.append([phase,node,round((start-self.start)*1000,3),round((perf_counter()-start)*1000,3)])
        return result

    def req(self, k, op, **fields):
        return self.timed(op,k,self.lab.host.board.agent,self.lab.t[k],op,dict(fields,run_id=self.rid))

    def trial(self, case):
        self.events = []
        self.start = perf_counter()
        scheduler = self.scheduler
        before = scheduler.rejections
        scheduler.peak = 0
        version = case["version"]
        data = dict(title="当班装载量",body=encode(case["table"]))
        if case["batch"]==1:
            self.entry = self.req("A","publish",request_id="sheet",scope="region",target_id=self.area,
                                  section="knowledge",**data)["entry_id"]
        elif case["batch"]%3==1:
            self.req("A","revise",entry_id=self.entry,expected_version=version-1,**data)
        serial = self.arm=="serial"
        instructions = {k:encode(v) for k,v in case["orders"].items()}
        tasks = {}
        if not serial:
            tasks = self.timed("dispatch","A",self.lab.dispatch,"A",instructions)
        work, rows = {}, {}
        def prepare(k):
            if serial:
                tasks.update(self.timed("dispatch","A",self.lab.dispatch,"A",{k:instructions[k]}))
            job = work[k] = self.timed("claim",k,self.lab.claim,k,tasks[k])
            order = json.loads(job["instruction"])
            if serial:
                matches = self.req(k,"search",scope="region",target_id=self.area,query=data["title"])
                entry = matches["items"][0]["entry_id"]
                doc = self.req(k,"read",entry_id=entry)
                hit = False
            else:
                # The publisher knows the approved reference. Pass the ID only, never skip the ACL.
                doc,hit = self.readers[k].read(self.rid,self.entry)
            prompt = (f"当前第{doc['version']}版表，每个仓库每车可装的箱数为{doc['body']}。"
                      f"从{order['warehouse']}运出{order['amount']}箱。求最少车次和最后一辆车空余箱位。"
                      "按[表版本数字,最少车次,空余箱位]给出answer。")
            rows[k]=dict(prompt=prompt,cache_hit=hit,version=doc["version"],ready=perf_counter())
            return prompt,self.live

        jobs = ((k,lambda k=k:prepare(k)) for k in NODES)
        deadline = monotonic()+150
        for k,result in scheduler.run(jobs,infer,deadline=deadline,prefetch=not serial):
            row = rows[k]
            if isinstance(result,Throttled) or "error" in result:
                error = "rate limited" if isinstance(result,Throttled) else result["error"]
                row.pop("ready")
                row.update(error=error,correct=False)
                self.timed("return",k,self.lab.host.result,self.t[k],**stage(work[k]),
                           status="failed",content=error)
                self.timed("ack","A",self.lab.host.task_status,self.t["A"],tasks[k],acknowledge=True)
                continue
            row.update(pid=result["pid"],model_ms=round(1000*(result["ended"]-result["started"]),3),
                       queue_ms=round(1000*(result["started"]-row.pop("ready")),3),
                       output=result["answer"],usage=result["usage"])
            self.timed("return",k,self.lab.finish,k,work[k],result["answer"])
            out = self.timed("ack","A",self.lab.receive,"A",tasks[k])
            order = case["orders"][k]
            cap = case["table"][order["warehouse"]]
            n = (order["amount"]+cap-1)//cap
            row["truth"] = [version,n,n*cap-order["amount"]]
            row["correct"] = grade(out,row["truth"]) if self.live else None
            check(row["version"]==version and out==row["output"],"stale or lost result")
        elapsed = perf_counter()-self.start
        check(len(rows)==len(NODES),"incomplete batch")
        return dict(arm=self.arm,batch=case["batch"],live=self.live,version=version,limit=scheduler.limit,
                    elapsed_ms=round(elapsed*1000,3),peak=scheduler.peak,throttled=scheduler.rejections-before,
                    events=self.events,workers=rows)


def main():
    from contextlib import ExitStack
    p = argparse.ArgumentParser()
    p.add_argument("out",type=Path)
    p.add_argument("--live",action="store_true")
    p.add_argument("--count",type=int,default=12)
    p.add_argument("--limit",type=int,default=3)
    args=p.parse_args()
    if args.live:
        load_env()
        m=Model()
        check(m.backend=="openai_compatible" and m.model.startswith("deepseek"),"requires DeepSeek")
    check(1<=args.limit<=len(NODES) and args.count>=1,"invalid count or limit")
    args.out.mkdir(parents=True,exist_ok=False)
    with ExitStack() as stack:
        pool=stack.enter_context(ProcessPoolExecutor(max_workers=args.limit))
        pids=[f.result() for f in [pool.submit(warm) for _ in range(args.limit)]]
        print("workers",pids,flush=True)
        streams={}
        for arm in ARMS:
            lab=stack.enter_context(Lab("tree",["A"+k for k in NODES],lambda *a,**kw:None,inbox_capacity=64))
            streams[arm]=Stream(lab,pool,arm,args.limit,args.live)
        log=stack.enter_context((args.out/"runs.jsonl").open("x",encoding="utf8"))
        for case in cases(args.count):
            for arm in case["arms"]:
                result=streams[arm].trial(case)
                result["model"]=m.model if args.live else "fixture"
                print(encode(result),file=log,flush=True)
                print(case["batch"],arm,result["elapsed_ms"],result["peak"],result["throttled"],
                      sum(bool(r["correct"]) for r in result["workers"].values()),flush=True)


if __name__=="__main__":
    main()
