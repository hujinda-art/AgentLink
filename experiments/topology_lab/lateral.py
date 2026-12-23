"""Independent native DSH participants with a non-forwarding control endpoint."""

import json
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tree_node_dsh.tree_api import TreeAPIError

from . import dsh_live as d
from .cases import LINKS, NODES
from .lateral_cases import prompt


def call(*args, **kwargs):
    for i in range(5):
        try:
            return d.call(*args, **kwargs)
        except TreeAPIError as e:
            if i == 4 or e.status not in (0, 500, 502, 503, 504):
                raise
            time.sleep(1 + i)


ROOT = Path(__file__).parent / "lateral"
ROOT.mkdir(exist_ok=True)
d.folder = Path("data/dsh-lateral")
d.folder.mkdir(exist_ok=True)


def save(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf8")
    for i in range(12):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if i == 11:
                raise
            time.sleep(0.2)


def setup(tag, edges, nodes=NODES):
    d.prefix = tag + "-"
    with ThreadPoolExecutor(2) as pool:
        ids = dict(zip("P" + nodes, pool.map(d.create, "P" + nodes)))
    d.TreeClient(d.url, d.who("P")["token"]).configure_runtime(
        "experiment", discoverable=True
    )
    for _ in range(35):
        live = {
            x["session_id"]
            for x in d.api("external-sessions")["sessions"]
            if x["presence"]["status"] == "online"
        }
        if {ids[n] for n in nodes} <= live:
            break
        time.sleep(2)
    else:
        raise RuntimeError("offline")
    keys = {n: "external:" + k for n, k in ids.items()}
    all_edges = edges + ["P" + n for n in nodes]
    g = d.api(
        "groups",
        {
            "topology": "graph",
            "template": "custom",
            "threads": [],
            "external_session_ids": list(ids.values()),
            "manager": keys["P"],
            "edges": [
                {"source_id": keys[u], "target_id": keys[v]} for u, v in all_edges
            ],
        },
    )
    assert {frozenset((x["source_id"], x["target_id"])) for x in g["edges"]} == {
        frozenset((ids[u], ids[v])) for u, v in all_edges
    }
    return ids, {"graph_id": g["graph_id"], "revision": g["revision"]}


def finish(ids, route):
    d.api("unlink", {"root_id": ids["P"], "revision": route["revision"]})
    d.TreeClient(d.url, d.who("P")["token"]).configure_runtime(
        "experiment", discoverable=False
    )
    park(ids)


def park(ids):
    # Stop polling only our own detached experiment nodes. Preserve their session history.
    directory = Path("data/tree-node-dsh")
    for n, session in ids.items():
        if n == "P":
            continue
        if d.who(n)["session_id"] != session:
            raise ValueError("cohort mismatch")
        store = d.StateStore(directory / f"desktop-{session}.json")
        state = store.load()
        if (
            state.get("dsh", {}).get("session_id")
            != (d.folder / (d.prefix + n + ".id")).read_text()
        ):
            raise ValueError("wrong native session")
        state["dsh"]["desktop_native"] = False
        store.save(state)
        d.TreeClient(d.url, d.who(n)["token"]).configure_runtime(
            "deepseek-harness", discoverable=False
        )


def send(ids, route, key, prompts):
    r = call(
        "graph/request",
        **route,
        request_id=key,
        tasks=[
            {
                "peer_id": ids[n],
                "instruction": prompt,
                "workspace_access": "read",
                "stage_timeout_seconds": 300,
                "task_timeout_seconds": 600,
            }
            for n, prompt in prompts.items()
        ],
    )
    rev = {v: k for k, v in ids.items()}
    return {rev[x["peer_id"]]: x["task_id"] for x in r["tasks"]}


def config(ids, route, n, edges):
    return (
        f"身份 {n}。同事通讯录 "
        + json.dumps({m: ids[m] for m in sorted(NODES) if m in ids})
        + f"。业务连接（均双向）{edges}。graph_id={route['graph_id']} revision={route['revision']}。"
        "P仅收卷，不参与业务。只读，无文件、网络或其他来源。五人各自交卷，禁止创建额外委托或使用黑板。"
        "可用graph_send发送业务消息(每条新request_id)，graph_messages(after=0)读信，处理后用返回的next_after再读确认。"
        "自行决定是否及如何交流。请在交卷前检查未读信，若需资料可稍候再查。通过tree_return_task提交。"
    )


def probe():
    ids, g = setup("check", ["AB"], "AB")

    def ask(key, p):
        tasks = send(
            ids, g, key, {n: config(ids, g, n, ["AB"]) + text for n, text in p.items()}
        )
        print("started", tasks)
        responses = {}
        while len(responses) < len(tasks):
            for n, task in tasks.items():
                if n in responses:
                    continue
                r = d.call("task-status", task_id=task, acknowledge=True)
                if r["result"] or r["status"] in ("failed", "cancelled", "timeout"):
                    responses[n] = r["result"]
                    print(n, responses[n])
            time.sleep(2)
        return responses

    ask(
        "probe1",
        {
            "A": "通信自检。向B发口令 R61，收到对方口令后交卷，返回收到的口令。",
            "B": "通信自检。向A发口令 H72，收到对方口令后交卷，返回收到的口令。",
        },
    )
    ask("probe2", {"A": "通信自检。向B发 Q93 后交卷，不等待。"})
    ask("probe3", {"B": "通信自检。请读信返回最新收到的口令。"})
    finish(ids, g)


def sample(ids, g, start, prev):
    rev = {v: k for k, v in ids.items()}
    with sqlite3.connect("file:data/harness.db?mode=ro", uri=True, timeout=8) as db:
        rows = db.execute(
            """select m.seq,e.created_at,m.sender_id,m.recipient_id,m.acknowledged,p.body
  from agent_graph_messages m join agent_session_events e using(seq)
  left join agent_payloads p using(seq) where m.graph_id=? and e.created_at>=? order by m.seq""",
            (g["graph_id"], start),
        ).fetchall()
        log = db.execute(
            """select e.seq,e.created_at,e.event,e.task_id,t.child_id from agent_session_events e
   join agent_tasks t on e.task_id=t.id where t.parent_id=? and e.session_id=t.parent_id and t.created_at>=? order by e.seq""",
            (ids["P"], start),
        ).fetchall()
    for seq, t, u, v, ack, body in rows:
        if seq not in prev:
            prev[seq] = {
                "seq": seq,
                "t": round(t - start, 3),
                "src": rev[u],
                "dst": rev[v],
                "text": json.loads(body)["text"] if body else None,
            }
        if ack and "ack" not in prev[seq]:
            prev[seq]["ack"] = round(time.time() - start, 3)
    return [
        {
            "seq": seq,
            "t": round(t - start, 3),
            "event": event,
            "task": task,
            "node": rev[child],
        }
        for seq, t, event, task, child in log
    ]


def wave(tag, num, phase, ids, g, edges):
    key = tag + "-" + str(phase)
    path = ROOT / (key + ".json")
    prompts = {n: config(ids, g, n, edges) + prompt(num, phase, n) for n in NODES}
    start = time.time()
    old = json.loads(path.read_text(encoding="utf8")) if path.exists() else None
    if old and old.get("complete"):
        return
    tasks = send(ids, g, key, prompts) if not old else {}
    print(key, "started", flush=True)
    waves = {n: [task] for n, task in tasks.items()}
    replies = {n: [] for n in NODES}
    msgs = {}
    notified = {}
    if old:
        replies = old["replies"]
        waves = old["tasks"]
        tasks = {n: w[-1] for n, w in waves.items() if len(w) > len(replies[n])}
        msgs = {m["seq"]: m for m in old["messages"]}
        with sqlite3.connect("file:data/harness.db?mode=ro", uri=True) as db:
            start = (
                db.execute(
                    "select created_at from agent_tasks where id=?", (waves["A"][0],)
                ).fetchone()[0]
                - old["events"][0]["t"]
            )
        notified = old.get("notified", {})
    nudges = old.get("nudges", []) if old else []
    end = None
    while True:
        for n, task in list(tasks.items()):
            r = call("task-status", task_id=task, acknowledge=True)
            if r["status"] == "waiting_subtask" and task not in nudges:
                call(
                    "task-message",
                    task_id=task,
                    kind="note",
                    request_id="wake-" + task,
                    text="收件箱检查提醒。没有下游任务，请检查 graph_messages 并按原题独立交卷。",
                )
                nudges.append(task)
            if r["status"] in (
                "completed",
                "cancelled",
                "failed",
                "timeout",
                "declined",
                "overall_timeout",
                "queue_timeout",
                "needs_clarification",
            ):
                replies[n].append(
                    {
                        "task": task,
                        "status": r["status"],
                        "output": (r.get("result") or {}).get("output"),
                    }
                )
                del tasks[n]
        events = sample(ids, g, start, msgs)
        now = time.time()
        pending = {}
        for m in msgs.values():
            n = m["dst"]
            if n != "P" and "ack" not in m and m["seq"] > notified.get(n, 0):
                pending[n] = m["seq"]
        for n, seq in pending.items():
            if n in tasks or len(waves[n]) >= 3 or now - start > 145:
                continue
            notified[n] = seq
            text = (
                f"第{phase}期收件箱提醒。请检查新消息，按需处理并重交自己的答案。"
                + prompts[n]
            )
            tasks[n] = send(ids, g, key + n + str(len(waves[n])), {n: text})[n]
            waves[n].append(tasks[n])
        saved = {
            "key": key,
            "edges": edges,
            "prompts": prompts,
            "tasks": waves,
            "replies": replies,
            "events": events,
            "messages": list(msgs.values()),
            "nudges": nudges,
            "notified": notified,
        }
        save(path, saved)
        if not tasks:
            if end is not None and now - end >= 3:
                break
            end = end or now
        else:
            end = None
        if now - start > 740:
            raise RuntimeError("deadline")
        time.sleep(1.5)
    saved["complete"] = True
    save(path, saved)
    print(
        key,
        "done",
        events[-1]["t"],
        len(msgs),
        {
            n: v[-1]["output"][:75] if v[-1]["output"] else None
            for n, v in replies.items()
        },
        flush=True,
    )


def run(num, top, repeat=False, resume=False):
    tag = "L" + num + "-" + top
    cohort = ("repeat-" if repeat else "") + tag
    edges = LINKS[top]
    if resume:
        d.prefix = cohort + "-"
        ids = {n: d.who(n)["session_id"] for n in "PABCDE"}
        group = next(
            group for group in d.api("groups")["groups"] if group["root_id"] == ids["P"]
        )
        if group["revision"] != 1 or set(ids.values()) != {
            m["session_id"] for m in group["members"]
        }:
            raise ValueError("changed group")
        g = {k: group[k] for k in ("graph_id", "revision")}
    else:
        if list(d.folder.glob(cohort + "-*")) or list(ROOT.glob(tag + "-*.json")):
            raise ValueError("use fresh cohort")
        ids, g = setup(cohort, edges)
    for phase in range(1, 3 if num in ("27", "28") else 2):
        wave(tag, num, phase, ids, g, edges)
    finish(ids, g)


if __name__ == "__main__":
    for pair in sys.argv[1:]:
        resume = pair.startswith("resume-")
        pair = pair.removeprefix("resume-")
        repeat = pair.startswith("repeat-")
        if repeat:
            pair = pair.removeprefix("repeat-")
            ROOT = Path(__file__).parent / "lateral" / "repeat"
            ROOT.mkdir(exist_ok=True)
        else:
            ROOT = Path(__file__).parent / "lateral"
        if pair not in [
            "27-tree",
            "27-hybrid",
            "28-star",
            "28-graph",
            "29a-tree",
            "29a-hybrid",
            "29b-tree",
            "29b-hybrid",
        ]:
            raise ValueError(pair)
        run(*pair.split("-"), repeat=repeat, resume=resume)
