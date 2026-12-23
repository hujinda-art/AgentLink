"""Offline acceptance: run each source in a fresh interpreter, with isolated SQLite databases."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
import json
from pathlib import Path
import sys
import unittest

from . import common, faults, hybrid, parallel, pressure, transport
from .common import Lab, Trace, check

MODES = ("tree", "graph", "hybrid")


def select(source):
    # Replace the lab dependencies only, never patch a production implementation.
    if source == "dev":
        return
    sys.path.insert(0, str(Path(source, "src").resolve()))
    core = import_module("agentlink.host.core")
    sessions = import_module("agentlink.host.sessions")
    protocol = import_module("agentlink.host.session_protocol")
    client = import_module("agentlink.sessions.client")
    check(Path(core.__file__).resolve().is_relative_to(Path(source).resolve()), core.__file__)
    common.Store = core.Store
    common.SessionExchange = faults.SessionExchange = sessions.SessionExchange
    faults.SessionConflict = sessions.SessionConflict
    faults.ACTIVE_STATUSES = protocol.ACTIVE_STATUSES
    faults.SessionClient = client.SessionClient


def failures(log):
    rows = []
    for mode in MODES:
        for case in faults.CASES:
            now = [1000]
            error = None
            try:
                edges = ["AB", "BC", "AD"]
                peers = None
                if mode == "hybrid":
                    edges, peers = ["AB", "AD"], ["BC", "CA"]
                with Lab(mode, edges, log, peer_edges=peers, clock=lambda: now[0],
                         queue_timeout=10, stage_timeout=20, inbox_capacity=1) as lab:
                    faults.exercise(lab, case, now)
                    with lab.host._connect() as db:
                        check(not db.execute(f"SELECT 1 FROM agent_tasks WHERE status IN {faults.ACTIVE_STATUSES}").fetchone(),
                              "unfinished task")
            except Exception as exc:
                error = f"{type(exc).__name__} {exc}"
            rows.append(dict(mode=mode, case=case, error=error))
            log("fault", **rows[-1])
    return rows


def exchange(mode, log):
    # The same identity can speak in both directions within an accepted task.
    count = Counter()
    peers = ["BC"] if mode == "hybrid" else None
    with Lab(mode, ["AB","AC"], log, peer_edges=peers) as lab, ThreadPoolExecutor(4) as pool:
        for i in range(5):
            jobs = lab.dispatch("A", dict(B="左", C="右"))
            work = {k: lab.claim(k, j) for k,j in jobs.items()}
            futures = [pool.submit(transport.channel, lab, j, a,b, f"{mode}-{i}-{a}{b}", 20,42)
                       for k,j in jobs.items() for a,b in [("A",k),(k,"A")]]
            for f in futures:
                count.update(f.result())
            for k,j in jobs.items():
                lab.finish(k,work[k],k)
                check(lab.receive("A",j)==k,"wrong result")
    check(count["read"]==count["sent"]==400 and not any(count[k] for k in transport.ERRORS),count)
    return dict(count)


def workspace():
    suite = import_module("tests.test_session_lifecycle")
    suite.Store, suite.SessionExchange = common.Store,common.SessionExchange
    suite.SessionConflict = faults.SessionConflict
    suite.DispatchRequestConflict = import_module(common.SessionExchange.__module__).DispatchRequestConflict
    items = [suite.LifecycleTest(n) for n in unittest.defaultTestLoader.getTestCaseNames(suite.LifecycleTest)
             if any(t in n for t in ("workspace","file_","two_writers","shared_read","independent_fifo"))]
    result = unittest.TestResult()
    unittest.TestSuite(items).run(result)
    return dict(total=result.testsRun, errors=[(str(k),v[-450:]) for k,v in result.failures+result.errors])


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("source", choices=["dev","agentlink","AgentLink-release"])
    parser.add_argument("output", type=Path)
    args=parser.parse_args()
    select(args.source)
    args.output.mkdir(exist_ok=True, parents=True)
    results={}
    path=args.output / (args.source+"-common.json")
    with path.with_suffix(".jsonl").open("x", encoding="utf8") as f:
        log=Trace(f)
        def run(name, fn):
            try:
                results[name]=fn()
            except Exception as exc:
                results[name]={"error":repr(exc)}
            f.flush()
            path.write_text(json.dumps(results,ensure_ascii=False,indent=2), encoding="utf8")
            print(name,flush=True)
        run("matrix", lambda: hybrid.run(log,5))
        run("faults",lambda: failures(log))
        run("workspace",workspace)
        for mode in MODES:
            run(mode+"_messages",lambda:exchange(mode,log))
            run(mode+"_fifo",lambda:list(pressure.burst(mode,9,2,1024,0,log,waves=10,mixed=True)))
        for policy in ("tree_async","graph_async"):
            run(policy, lambda: parallel.one(log,policy,0.05,0))
    if any(isinstance(r,dict) and (r.get("error") or r.get("errors")) for r in results.values()) or any(
            r["error"] for r in results["faults"]):
        raise SystemExit("See failed checks in "+str(path))


if __name__=="__main__":
    main()
