"""Isolated real SessionExchange, with scripted participants and event tracing."""
import json
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_harness.core import Store
from agent_harness.sessions import SessionExchange


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def check(condition, detail):
    if not condition:
        raise AssertionError(detail)


def stage(task):
    return {k: task[k] for k in ("task_id", "attempt", "stage")}


class Trace:
    def __init__(self, stream):
        self.stream = stream
        self.start = time.perf_counter()
        self.lock = threading.Lock()

    def __call__(self, event, **details):
        with self.lock:
            self.stream.write(encode(dict(t=round(time.perf_counter()-self.start, 6),
                                          event=event, **details)) + "\n")


class Lab:
    def __init__(self, mode, edges, log, *, peer_edges=None, **options):
        self.mode, self.log = mode, log
        self.tmp = TemporaryDirectory()
        self.store = Store(Path(self.tmp.name)/"lab.db")
        self.host = SessionExchange(self.store.connect, **({"stage_timeout": 240} | options))
        nodes = {x: self.host.register(x) for x in dict.fromkeys(x for edge in [*edges, *(peer_edges or [])] for x in edge)}
        self.t = {k: v["token"] for k, v in nodes.items()}
        self.ids = {k: v["session_id"] for k, v in nodes.items()}
        self.serial = 0
        if mode == "hybrid" and peer_edges is None:
            peer_edges = []
        if mode in ("graph", "hybrid") and peer_edges is not None:
            root, *others = self.t.values()
            pairs = [*edges, *peer_edges] if mode == "graph" else peer_edges
            links = [{"parent_id": self.ids[p], "child_id": self.ids[c]} for p, c in edges] if mode == "hybrid" else []
            self.group = self.host.create_graph(root, others, "custom", topology=mode, links=links,
                edges=[{"source_id": self.ids[p], "target_id": self.ids[c]} for p, c in pairs],
                manager_id=next(iter(self.ids.values())))
        elif mode == "graph":
            root, *others = self.t.values()
            self.group = self.host.create_graph(root, others, manager_id=next(iter(self.ids.values())))
        else:
            for p, c in edges:
                self.host.change_binding(self.t[p], self.t[c], bind=True)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.tmp.cleanup()

    def dispatch(self, parent, instructions, upstream=None, background=True):
        self.serial += 1
        token = self.t[parent]
        up = stage(upstream) if upstream else None
        key = f"job-{self.serial}"
        if self.mode in ("graph", "hybrid"):
            receipt = self.host.graph.request(token, [
                {"peer_id": self.ids[c], "instruction": msg} for c, msg in instructions.items()
            ], self.group["graph_id"], self.group["revision"], key, up)
        elif len(instructions) == 1:
            child, msg = next(iter(instructions.items()))
            receipt = {"tasks": [self.host.delegate(token, self.ids[child], msg, upstream=up,
                                                    request_id=key, background=background)]}
        else:
            receipt = self.host.delegate_many(token, [
                {"child_id": self.ids[c], "instruction": msg} for c, msg in instructions.items()
            ], upstream=up, request_id=key, background=background)
        jobs = {}
        for item in receipt["tasks"]:
            task = item["task_id"]
            view = self.host.task_status(token, task)
            child = next(n for n in instructions if self.ids[n] == view["child_id"])
            jobs[child] = task
            self.log("dispatch", mode=self.mode, sender=parent, receiver=child, task=task,
                     upstream=up, instruction=instructions[child])
        check(jobs.keys() == instructions.keys(), "wrong dispatch targets")
        return jobs

    def claim(self, node, task):
        work = self.host.claim(self.t[node])
        check(work and work["task_id"] == task, ("claim", node, task))
        self.log("claim", node=node, **stage(work))
        return work

    def finish(self, node, work, output):
        receipt = self.host.result(self.t[node], **stage(work), status="completed", content=output)
        check(receipt["status"] == "completed", receipt)
        self.log("return", node=node, output=output, **stage(work))

    def receive(self, parent, task):
        view = self.host.task_status(self.t[parent], task, acknowledge=True)
        check(view["status"] == "completed" and view["result"], ("missing result", task))
        self.log("result_read", node=parent, task=task)
        return view["result"]["output"]
