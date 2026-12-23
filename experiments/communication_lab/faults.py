"""Controlled faults. Virtual time for deadlines, actual SQLite for every transition."""
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter

from agent_harness.sessions import SessionConflict, SessionExchange
from agent_harness.session_protocol import ACTIVE_STATUSES
from agent_sessions.client import SessionClient
from .common import Lab, check, stage

CASES = {
    "offline": "离线拒绝，恢复租约后可派发",
    "occupied": "占用期间排队，释放后领取",
    "unclaimed": "未领取到期，拒绝迟到唤醒",
    "lost_dispatch": "提交后丢失响应，原键重试只派发一次",
    "concurrent_dispatch": "八路同键请求只生成一项任务",
    "lost_result": "回包响应丢失，原样重试成功且拒绝覆盖",
    "full": "满箱暂存，确认后补传并恢复 ready",
    "late": "软超时后接收迟到回包，硬截止拒绝改写",
    "extend": "延期批准后续跑，拒绝旧阶段回包",
    "middle": "中间节点软超时，下游继续回传",
    "restart": "重建宿主，恢复暂停阶段与未确认的回包，绑定仍可用",
    "rebind": "执行中断开连接，取消排队项并保留运行项回传",
    "cycle": "阻止闭环依赖",
}


def rejected(fn, reason=""):
    try:
        fn()
    except SessionConflict as exc:
        check(reason in str(exc), str(exc))
        return
    raise AssertionError("unexpected acceptance")


def exercise(lab, case, now):
    h, t, ids = lab.host, lab.t, lab.ids
    a, b = t["A"], t["B"]

    def send():
        return lab.dispatch("A", {"B": "work"})["B"]

    def status(task):
        return h.task_status(a, task)["status"]

    def check_new_work():
        task = send()
        lab.finish("B", lab.claim("B", task), "fresh")
        check(lab.receive("A", task) == "fresh", "failed recovery")

    if case == "offline":
        h.worker_presence(b, "lease", True)
        now[0] += 31
        rejected(send, "离线")
        h.worker_presence(b, "lease", True)
        check_new_work()
        return
    if case in ("lost_dispatch", "concurrent_dispatch"):
        class Client(SessionClient):
            attempts = 0

            def request(self, endpoint, data=None, **kwargs):
                self.attempts += 1
                if lab.mode == "tree":
                    reply = h.delegate(a, ids["B"], "work", request_id=data["request_id"])
                else:
                    reply = h.graph.request(a, [{"peer_id": ids["B"], "instruction": "work"}],
                                            lab.group["graph_id"], lab.group["revision"], data["request_id"])
                if case == "lost_dispatch" and self.attempts == 1:
                    raise TimeoutError("injected loss after database commit")
                return reply

        def attempt(_):
            client = Client()
            reply = client.dispatch("/delegate" if lab.mode == "tree" else "/graph/request", {"request_id": "retry"})
            if case == "lost_dispatch":
                check(client.attempts == 2, "no retry")
            return (reply if lab.mode == "tree" else reply["tasks"][0])["task_id"]

        with ThreadPoolExecutor(max_workers=8) as pool:
            tasks = set(pool.map(attempt, range(8 if case == "concurrent_dispatch" else 1)))
        check(len(tasks) == 1, "duplicate dispatch")
        task = tasks.pop()
        lab.finish("B", lab.claim("B", task), "unique")
        check(lab.receive("A", task) == "unique" and not h.claim(b), "duplicate claim")
        return
    if case == "full":
        h.inbox_flow(a)
        h.configure_runtime(t["D"], "codex", "", False)
        batch = lab.dispatch("A", {"B":"first", "D":"second"})
        first, last = [lab.claim(n, batch[n]) for n in "BD"]
        lab.finish("B", first, "one")
        r = h.result(t["D"], **stage(last), status="completed", content="two")
        check(r.get("auto_retry") and r["status"] == "buffered" and h.inbox_flow(a)["signal"] == "busy", r)
        check([lab.receive("A", batch[k]) for k in "BD"] == ["one", "two"], "redelivery")
        check(h.inbox_flow(a)["signal"] == "ready", "stuck busy")
        return
    task = send()
    if case == "unclaimed":
        now[0] += 11
        check(not h.claim(b, expected=dict(task_id=task, attempt=1, stage=1))
              and status(task) == "queue_timeout", "stale wake")
        check_new_work()
        return
    work = lab.claim("B", task)
    if case == "occupied":
        queued = send()
        check(h.claim(b) is None and status(queued) == "queued", "busy")
        lab.finish("B", work, "first")
        lab.receive("A", task)
        lab.finish("B", lab.claim("B", queued), "second")
        check(lab.receive("A", queued) == "second", "queue")
    elif case == "lost_result":
        lab.finish("B", work, "same")
        lab.finish("B", work, "same")
        rejected(lambda: lab.finish("B", work, "changed"))
        events = [e for e in h.snapshot(a)["events"] if e["event"] == "completed"]
        check(len(events) == 1 and lab.receive("A", task) == "same", "duplicate result")
    elif case == "late":
        now[0] += 21
        r = h.result(b, **stage(work), status="completed", content="late")
        check(r["status"] == status(task) == "completed", r)
        check(lab.receive("A", task) == "late", "lost late result")
        other = send()
        second = lab.claim("B", other)
        now[0] = second["hard_deadline_at"]
        r = h.result(b, **stage(second), status="completed", content="too late")
        check(r["status"] == status(other) == "overall_timeout", r)
    elif case == "extend":
        h.request_extension(b, **stage(work), requested_seconds=30, reason="read", progress="half")
        seq = h.task_status(a, task)["result_seq"]
        h.decide_extension(a, task, seq, 30)
        resumed = lab.claim("B", task)
        rejected(lambda: lab.finish("B", work, "old"))
        now[0] += 21
        check(resumed["extension"]["progress"] == "half", "lost progress")
        lab.finish("B", resumed, "done")
        check(lab.receive("A", task) == "done", "missing result")
    elif case == "middle":
        child = lab.dispatch("B", {"C":"sub"}, work)["C"]
        now[0] += 4
        w = lab.claim("C", child)
        now[0] += 17
        check(status(task) == "overdue" and h.task_status(b, child)["status"] == "running", "premature cancellation")
        lab.finish("C", w, "late")
        check(lab.receive("B", child) == "late", "missing downstream")
        lab.finish("B", work, "summary")
        lab.receive("A", task)
    elif case == "restart":
        h.node_control(b, "suspend", "usage_limit_exceeded")
        now[0] += 18000
        lab.host = h = SessionExchange(lab.store.connect, stage_timeout=20, clock=lambda: now[0])
        h.recover_unfinished()
        check(status(task) == "suspended" and h.claim(b) is None, "restart")
        h.node_control(b, "resume")
        resumed = lab.claim("B", task)
        rejected(lambda: lab.finish("B", work, "late"))
        lab.finish("B", resumed, "recovered")
        now[0] += 18000
        lab.host = h = SessionExchange(lab.store.connect, stage_timeout=20, clock=lambda: now[0])
        h.recover_unfinished()
        h.prune_payloads()
        check(lab.receive("A", task) == "recovered", "missing durable result")
        check_new_work()
    elif case == "rebind":
        queued = send()
        if lab.mode == "tree":
            h.change_binding(a, b, bind=False)
            h.change_binding(t["D"], b, bind=True)
        elif lab.mode == "hybrid":
            h.configure_graph(a, "custom", [], 1, graph_id=lab.group["graph_id"],
                links=[dict(parent_id=ids[p],child_id=ids[c]) for p,c in ("AD","DB","BC")])
        else:
            h.configure_graph(a, "custom", [{"source_id": ids["B"], "target_id": ids["D"]}], 1)
        check(status(queued) == "cancelled", "old queue")
        lab.finish("B", work, "old")
        check(lab.receive("A", task) == "old", "lost original route")
    elif case == "cycle":
        if lab.mode == "tree":
            rejected(lambda: h.change_binding(t["C"], a, bind=True))
        else:
            child = lab.dispatch("B", {"C":"sub"}, work)["C"]
            w = lab.claim("C", child)
            rejected(lambda: lab.dispatch("C", {"A":"cycle"}, w), "循环")
            lab.finish("C", w, "done")
            lab.receive("B", child)
        lab.finish("B", work, "done")
        lab.receive("A", task)
    else:
        raise ValueError(case)


def run(log):
    rows = []
    for mode in ("tree", "graph"):
        for key, title in CASES.items():
            now = [1000]
            log("fault", mode=mode, case=key)
            start = perf_counter()
            error = None
            try:
                with Lab(mode, ["AB", "BC", "AD"], log, clock=lambda: now[0], queue_timeout=10,
                         stage_timeout=20, inbox_capacity=1) as lab:
                    exercise(lab, key, now)
                    with lab.host._connect() as db:
                        check(not db.execute(f"SELECT 1 FROM agent_tasks WHERE status IN {ACTIVE_STATUSES}").fetchone(),
                              "unfinished task")
            except Exception as exc:
                error = f"{type(exc).__name__} {exc}"
            row = dict(mode=mode, key=key, title=title, error=error, seconds=round(perf_counter()-start, 4))
            log("outcome", **row)
            rows.append(row)
    return {"rows": rows, "passed": sum(not r["error"] for r in rows)}
