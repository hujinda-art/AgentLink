"""Real elapsed waits, scaled work durations and independently scheduled actors."""
from concurrent.futures import ThreadPoolExecutor
from statistics import median
from threading import Event, Lock
from time import perf_counter, sleep

from .common import Lab, check


def one(log, policy, scale, run_id):
    mode = "graph" if policy == "graph_async" else "tree"
    times, guard = {}, Lock()
    with Lab(mode, ["XC", "CA", "CB"], log) as lab, ThreadPoolExecutor(max_workers=3) as pool:
        outer = lab.dispatch("X", {"C": "汇总"})["C"]
        coord = lab.claim("C", outer)
        start = perf_counter()

        def mark(name):
            with guard:
                times[name] = round(perf_counter()-start, 6)
                log("timing", policy=policy, repetition=run_id, name=name, elapsed=times[name])

        def independent():
            mark("C_start")
            sleep(40*scale)
            mark("C_done")

        if policy in ("serial", "sync"):
            for batch in (["A", "B"] if policy == "serial" else ["AB"]):
                jobs = lab.dispatch("C", {n: n for n in batch}, coord, background=False)

                def worker(node):
                    task = lab.claim(node, jobs[node])
                    mark(node+"_start")
                    sleep((30 if node == "A" else 60)*scale)
                    lab.finish(node, task, node)
                    mark(node+"_done")

                list(pool.map(worker, batch))
                coord = lab.claim("C", outer)
                received = {r["task_id"]: r["content"]["output"] for r in coord["subtask_results"]}
                check(all(received.get(task) == node for node, task in jobs.items()), "sync results")
                mark("C_read_"+batch)
            independent()
        else:
            jobs = lab.dispatch("C", {"A": "A", "B": "B"}, coord)
            check(lab.host.task_status(lab.t["X"], outer)["status"] == "running", "blocked C")
            ready = {name: Event() for name in ("note", "question", "answer", "first", "update")}

            def wait(key):
                check(ready[key].wait(10 + 90*scale), "timeout "+key)

            def send(node, task, kind, text):
                r = lab.host.send_task_message(lab.t[node], task, kind, text)
                check(r["status"] == "queued", r)
                mark(node+"_sent_"+text)
                ready[text].set()

            cursors = {}

            def read(node, task, text):
                wait(text)
                page = lab.host.read_task_updates(lab.t[node], task, cursors.get(node, 0))
                check(any(e["content"].get("text") == text for e in page["updates"]), text)
                cursors[node] = page["next_after"]
                mark(node+"_read_"+text)

            def x():
                sleep(10*scale)
                send("X", outer, "note", "note")

            def a():
                task = lab.claim("A", jobs["A"])
                mark("A_start")
                sleep(20*scale)
                send("A", jobs["A"], "question", "question")
                read("A", jobs["A"], "answer")
                sleep(5*scale)
                lab.finish("A", task, "A")
                mark("A_done")
                ready["first"].set()

            def b():
                task = lab.claim("B", jobs["B"])
                mark("B_start")
                sleep(45*scale)
                read("B", jobs["B"], "update")
                sleep(15*scale)
                lab.finish("B", task, "B")
                mark("B_done")

            workers = [pool.submit(fn) for fn in (x, a, b)]
            mark("C_start")
            sleep(10*scale)
            read("C", outer, "note")
            sleep(10*scale)
            read("C", outer, "question")
            sleep(5*scale)
            send("C", jobs["A"], "answer", "answer")
            sleep(5*scale)
            wait("first")
            page = lab.host.read_task_updates(lab.t["C"], outer, cursors["C"])
            results = [e["content"]["output"] for e in page["updates"] if e["event"] == "completed"]
            check(results == ["A"] and lab.host.task_status(lab.t["C"], jobs["B"])["status"] == "running",
                  "first result blocked")
            mark("C_read_A")
            sleep(10*scale)
            mark("C_done")
            sleep(5*scale)
            send("C", jobs["B"], "note", "update")
            for worker in workers:
                worker.result()
            last = lab.host.read_task_updates(lab.t["C"], outer, page["next_after"])
            check([e["content"]["output"] for e in last["updates"] if e["event"] == "completed"] == ["B"],
                  "second result missing")
            mark("C_read_B")
            check(times["C_start"] < times["A_done"] < times["C_read_A"] < times["C_done"] < times["B_done"],
                  "overlap failed")
        lab.finish("C", coord, "AB")
        check(lab.receive("X", outer) == "AB", "final result")
        mark("X_read")
        return times


def run(log, repeats=3, scale=0.05):
    out = {}
    for policy in ("serial", "sync", "tree_async", "graph_async"):
        trials = [one(log, policy, scale, i) for i in range(repeats)]
        seconds = median(item["X_read"] for item in trials)
        out[policy] = dict(median_seconds=seconds, runs=trials,
                           speedup=round(out.get("serial", {}).get("median_seconds", seconds)/seconds, 3))
    return out
