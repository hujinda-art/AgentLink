"""Offline probes of the Strict retrieve path and capacity fallback, without credentials."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from random import Random
from threading import Barrier, Thread, Lock
from time import monotonic, perf_counter, sleep
from unittest.mock import patch

from .common import Lab, check, encode
from .headless import NODES, Stream, cases


def injected():
    """Expose one HTTP 429 while two successful calls remain in flight."""
    history = []
    guard = Lock()
    start = monotonic()
    active = 0
    initial = Barrier(3)
    class Fixture(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass

        def do_POST(self):
            nonlocal active
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompt = data["messages"][1]["content"]
            with guard:
                active += 1
                attempt = len(history)+1
                record = dict(attempt=attempt,started=round(monotonic()-start,4),
                              active=active,code=429 if attempt==2 else 200,prompt=prompt)
                history.append(record)
            if attempt<=3:
                initial.wait(timeout=5)
            sleep(.015 if attempt==2 else .09)
            with guard:
                active -= 1
                record["ended"]=round(monotonic()-start,4)
            body=encode({"choices":[{"message":{"content":'{"answer":[0],"note":"fixture"}'}}]}).encode()
            self.send_response(record["code"])
            if attempt==2:
                self.send_header("Retry-After","1")
            self.send_header("Content-Length",str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1",0),Fixture) as http, ThreadPoolExecutor(3) as pool, \
            Lab("tree",["A"+k for k in NODES],lambda *a,**kw:None,inbox_capacity=64) as lab, \
            patch.dict(os.environ,MODEL_BASE_URL=f"http://127.0.0.1:{http.server_port}/v1",
                       AGENT_MODEL_BACKEND="openai_compatible",MODEL_NAME="fixture",MODEL_API_KEY="fixture",
                       NO_PROXY="127.0.0.1",no_proxy="127.0.0.1"):
        thread=Thread(target=http.serve_forever,daemon=True)
        thread.start()
        try:
            stream=Stream(lab,pool,"parallel",3,True)
            stream.scheduler.cooldown=1
            rows=[]
            for case in cases(3):
                if case["batch"]==3:
                    sleep(max(0,stream.scheduler.serial_until-monotonic())+.01)
                rows.append(stream.trial(case))
        finally:
            http.shutdown()
            thread.join()
    check([r["peak"] for r in rows]==[3,1,3],"unexpected concurrency after cooldown")
    check([r["throttled"] for r in rows]==[1,0,0],"rejection count")
    check(len(history)==13 and history[3]["started"]-history[1]["ended"]>=.99,"backoff not honored")
    check(all(h["active"]==1 for h in history[3:9]),"retry not serialized")
    check(Counter(h["prompt"] for h in history if h["code"]==200)==
          Counter(w["prompt"] for r in rows for w in r["workers"].values()),"duplicate or lost request")
    for row in rows:
        for op in ["claim","return","ack"]:
            check(sum(e[0]==op for e in row["events"])==4,"duplicate delivery")
    return dict(source="local-http-fixture",peak=[r["peak"] for r in rows],
                backoff_seconds=round(history[3]["started"]-history[1]["ended"],4),history=history,
                batches=[dict(batch=r["batch"],events=r["events"]) for r in rows])


def lookup(count=40):
    """Same reader, shared SQLite, fresh query in either arm. Alternate order."""
    rng=Random(223)
    rows=[]
    with Lab("tree",["AB"],lambda *a,**kw:None) as lab:
        lab.host.create_tree(lab.t["A"],[lab.t["B"]],"star")
        board=lab.host.board
        run=board.operator(lab.ids["A"],1,"open",admin_id=lab.ids["A"])
        rid=run["run_id"]
        cfg=board.operator(lab.ids["A"],1,"create-region",rid,policy_revision=run["policy_revision"],
                           name="仓储",members=list(lab.ids.values()),deciders=[])
        scope=dict(scope="region",target_id=cfg["regions"][0]["region_id"])
        def call(k,op,**args):
            return board.agent(lab.t[k],op,dict(run_id=rid,**args))
        for n in range(count):
            title=f"运力-{n:04}"
            body=encode([rng.randrange(14,60) for _ in range(48)])
            key=call("A","publish",request_id=str(n),section="knowledge",title=title,body=body,**scope)["entry_id"]
            for arm in rng.sample(["split","combined"],2):
                tic=perf_counter()
                if arm=="split":
                    entry,=call("B","search",query=title,**scope)["items"]
                    result=call("B","read",entry_id=entry["entry_id"])
                else:
                    result,=call("B","retrieve",query=title,**scope)["items"]
                ms=(perf_counter()-tic)*1000
                check(result["entry_id"]==key and result["body"]==body,"mismatched document")
                rows.append(dict(n=n,arm=arm,ms=round(ms,4)))
    return rows


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("out",type=Path)
    path=p.parse_args().out
    data=dict(fallback=injected(),lookup=lookup())
    with path.open("x",encoding="utf8") as f:
        print(encode(data),file=f)
    print("offline probes passed")
