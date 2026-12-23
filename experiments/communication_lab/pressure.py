"""Fan-in bursts with a delayed reader and real host-managed Codex buffering."""
import math
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor

from .common import Lab, check, stage


def percentile(values, fraction):
    return round(sorted(values)[math.ceil(len(values)*fraction)-1]*1000, 2)


def burst(mode, nodes, capacity, size, delay, log, waves=1, mixed=False):
    names = [f"W{i}" for i in range(1, nodes)]
    edges = [("P", n) for n in names]
    with Lab(mode, edges, log, inbox_capacity=capacity) as lab:
        h, parent = lab.host, lab.t["P"]
        h.inbox_flow(parent)
        backends = ("codex", "deepseek-harness", "opencode") if mixed else ("codex",)
        for index, n in enumerate(names):
            h.configure_runtime(lab.t[n], backends[index % len(backends)], "", False)
        cursor = 0
        for wave in range(waves):
            h.prune_payloads()
            jobs = lab.dispatch("P", {n: f"check-{wave}-{n}" for n in names})
            claimed = {n: lab.claim(n, jobs[n]) for n in names}
            payloads = {jobs[n]: f"{wave}/{n}".ljust(size, "x") for n in names}
            started, latencies = {}, []

            def produce(n):
                task = jobs[n]
                started[task] = time.perf_counter()
                r = h.result(lab.t[n], **stage(claimed[n]), status="completed", content=payloads[task])
                check(r["status"] == "completed" or (r["status"] == "buffered" and r.get("auto_retry")), r)
                return int(r["status"] == "buffered")

            begin = time.perf_counter()
            cpu = time.process_time()
            with ThreadPoolExecutor(max_workers=min(32, len(names))) as workers:
                buffered = sum(workers.map(produce, names))
            flow = h.inbox_flow(parent)
            peak = flow["unread"]
            check(peak == min(len(names), capacity) and buffered == len(names)-peak, "overflow")
            check((flow["signal"] == "busy") == (peak == capacity), flow)
            busy_start = time.perf_counter() if peak == capacity else None
            ready_ms = None
            seen = set()
            while len(seen) < len(names):
                page = h.snapshot(parent, cursor)
                check(page["next_cursor"] > cursor, "stalled outbox")
                cursor = page["next_cursor"]
                for event in page["events"]:
                    if event["event"] != "completed":
                        continue
                    task = event["task_id"]
                    check(task in payloads and task not in seen, "duplicate or unexpected result")
                    if delay:
                        time.sleep(delay/1000)
                    check(event["content"]["output"] == payloads[task], "payload mismatch")
                    flow = h.inbox_flow(parent, event_seq=event["seq"])
                    now = time.perf_counter()
                    if busy_start is not None and ready_ms is None and flow["signal"] == "ready":
                        ready_ms = round((now-busy_start)*1000, 2)
                    seen.add(task)
                    check(flow["unread"] == min(capacity, len(names)-len(seen)), flow)
                    latencies.append(now-started[task])
                    log("ack", task=task, ms=round(latencies[-1]*1000, 3), signal=flow["signal"])
            elapsed = time.perf_counter()-begin
            check(flow["signal"] == "ready" and not h._result_outbox, "not drained")
            with h._connect() as db:
                count = db.execute("SELECT count(*) FROM agent_session_events WHERE session_id=? AND event='completed'",
                                   (lab.ids["P"],)).fetchone()[0]
                check(count == (wave+1)*len(names), "event count mismatch")
                db_bytes = db.execute("PRAGMA page_count").fetchone()[0]*db.execute("PRAGMA page_size").fetchone()[0]
            row = dict(mode=mode, nodes=nodes, capacity=capacity, bytes=size, delay_ms=delay, mixed=mixed,
                       wave=wave, delivered=len(seen), buffered=buffered, peak=peak, ready_ms=ready_ms,
                       seconds=round(elapsed, 4), per_second=round(len(seen)/elapsed, 2),
                       cpu_seconds=round(time.process_time()-cpu, 4), db_bytes=db_bytes,
                       python_bytes=tracemalloc.get_traced_memory()[0],
                       **{f"p{q}_ms": percentile(latencies, q/100) for q in (50, 95, 99, 100)})
            log("pressure", **row)
            yield row


def run(log, waves=1, mixed=False):
    rows = []
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        for mode in ("tree", "graph"):
            # Vary one factor at a time. Graph groups are limited to 32 participants.
            sizes = [2, 5, 10, 20, 32] + ([50, 100] if mode == "tree" else [])
            matrix = [(n, 5, 1024, 0) for n in sizes]
            matrix += [(20, cap, 1024, 0) for cap in (1, 10, 20)]
            matrix += [(20, 5, size, 0) for size in (100, 8192, 16000)]
            matrix += [(20, 5, 1024, delay) for delay in (10, 100)]
            for params in matrix:
                rows.extend(burst(mode, *params, log, waves, mixed))
    finally:
        if not tracing:
            tracemalloc.stop()
    return {"rows": rows, "delivered": sum(r["delivered"] for r in rows),
            "buffered": sum(r["buffered"] for r in rows)}
