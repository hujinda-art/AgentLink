"""Live native DSH pilot on the local dev panel. Run once per isolated cohort."""

import json
import time
from pathlib import Path

from tree_node_dsh.acp import AcpClient
from tree_node_dsh.state import StateStore
from tree_node_dsh.tree_api import TreeClient

folder = Path("data/topo-dsh-pilot")
url = "http://127.0.0.1:8765"


def create(n):
    f = folder / ((prefix if n != "P" else "") + n + ".id")
    if n != "P" and not f.exists():
        client = AcpClient(
            r"E:\ds-harness\resources\runtime\cli\bin\dsh.cmd",
            cwd=str(folder.resolve()),
            permission="reject",
        )
        try:
            client.ensure()
            f.write_text(client.session_id)
        finally:
            client.close()
    store = StateStore(folder / (prefix + n + ".json"))
    x = store.load()
    if not x:
        x = TreeClient(url).register("拓扑实验-" + prefix + n)
        store.save(x)
    if n != "P":
        k = f.read_text()
        TreeClient(url, x["token"]).configure_runtime(
            "deepseek-harness",
            discoverable=True,
            conversation={
                "session_id": k,
                "workspace": str(folder.resolve()),
                "title": "拓扑实验-" + n,
            },
        )
        StateStore(
            Path("data/tree-node-dsh") / ("desktop-" + x["session_id"] + ".json")
        ).save(
            {
                "tree": x,
                "dsh": {
                    "session_id": k,
                    "cwd": str(folder.resolve()),
                    "require_existing_session": True,
                    "desktop_native": True,
                },
            }
        )
    return x["session_id"]


def who(n):
    return StateStore(folder / (prefix + n + ".json")).load()


def call(p, **kw):
    return TreeClient(url, who("P")["token"]).request("POST", "/sessions/" + p, kw)


import urllib.request as u

base = "http://127.0.0.1:8765"


def api(p, d=None):
    req = u.Request(
        base + "/tree-panel/api/" + p,
        None if d is None else json.dumps(d).encode(),
        {"Origin": base, "X-AgentLink-Panel": "1", "Content-Type": "application/json"},
    )
    try:
        with u.urlopen(req, timeout=30) as r:
            return json.load(r)
    except u.HTTPError as e:
        raise ValueError(e.read().decode()[:300])


import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor

from experiments.topology_lab.cases import CHANGE, LINKS, NODES, dataset

prefix = ""
out = Path("experiments/topology_lab/dsh")
out.mkdir(exist_ok=True)


def setup(top):
    global prefix, ids, group
    prefix = "" if top == "star" else top + "-"
    with ThreadPoolExecutor(2) as pool:
        ids = dict(zip("PABCDE", pool.map(create, "PABCDE")))
    TreeClient(url, who("P")["token"]).configure_runtime(
        "topology-pilot", discoverable=True
    )
    for _ in range(20):
        live = {
            x["session_id"]
            for x in api("external-sessions")["sessions"]
            if x["presence"]["status"] == "online"
        }
        if {ids[n] for n in NODES} <= live:
            break
        time.sleep(2)
    else:
        raise RuntimeError("offline")
    old = next((x for x in api("groups")["groups"] if x["root_id"] == ids["P"]), None)
    kind = top if top in ("graph", "hybrid") else "tree"
    ex = {n: "external:" + v for n, v in ids.items()}
    edges = ["PA"] + LINKS[top]
    peers = edges if top == "graph" else ["DE"] if top == "hybrid" else []
    opts = {
        "topology": kind,
        "threads": [],
        "external_session_ids": list(ids.values()),
        "template": "custom",
        "links": [
            {"parent_id": ex[a], "child_id": ex[b]}
            for a, b in edges
            if a + b not in peers
        ],
        "edges": [{"source_id": ex[a], "target_id": ex[b]} for a, b in peers],
    }
    if kind == "tree":
        opts["root_key"] = ex["P"]
    else:
        opts["manager"] = ex["P"]
    if old:
        assert {m["session_id"] for m in old["members"]} == set(ids.values())
        group = old
    else:
        group = api("groups", opts)
    print("ready", top, group["revision"], flush=True)


def role(n, prompt):
    x = {"root_id": ids["P"], "session_id": ids[n], "revision": group["revision"]}
    old = api("node-config", dict(x, action="read"))
    return api(
        "node-config",
        dict(
            x, action="save", version=old["version"], role="实验成员" + n, prompt=prompt
        ),
    )


def issue(top, exp, phase=1, draft=None):
    problem, data = dataset(exp)
    tag = f"DSH-{top}-{exp}-{phase}"
    edges = LINKS[top]
    guide = "本轮独立合成实验，仅用本题数据及本轮协作回包，不得查历史、外部资料或项目文件。可用本地无文件的算术计算，不写文件。P仅为交卷入口，不分派给P。"
    route = (
        "成员代号与会话尾缀"
        + str({k: v[-8:] for k, v in ids.items()})
        + "。可用连接"
        + str(edges)
        + "。"
    )
    for n in NODES:
        private = str(data[n]) if exp != 24 else "审计数据由A按需下发。"
        if phase == 2 and n == "D":
            private += CHANGE
        role(
            n,
            f"{tag} 你是{n}。{guide}{route}你的本轮资料：{private}。接到委派后按需向直属下级或可用平级分工、收回再交卷。缺资料请向持有者沿合法连接询问。",
        )
    if exp == 24:
        problem += "订单数据" + json.dumps(data["A"], separators=(",", ":"))
    if exp == 26:
        problem = (
            problem.split("A必须")[0]
            + '交付格式 {"plan":[三个整数],"cost":整数,"revision":"版本码"}。'
        )
        if phase == 1:
            problem += "当前只交初版V0，供应商将在交卷后通知D变更。"
        else:
            problem += (
                "上轮初稿"
                + str(draft)[:350]
                + "。供应商变更只通知了D，请交修订版并附新版本码。"
            )
    instruction = (
        tag
        + " 你是A，负责汇总交卷。"
        + guide
        + route
        + problem
        + "请实际使用原生协作工具，与队友协作并自主分工。不要猜测缺失资料。并行分工请合批，给下级充分时间，等回包后核验；资料齐全就交卷。所有任务只读。"
        "通过tree_return_task提交，正文直接给题目所要求的JSON，不要代码围栏和解释。"
    )
    payload = {
        "instruction": instruction,
        "stage_timeout_seconds": 300,
        "task_timeout_seconds": 600,
        "workspace_access": "read",
    }
    if group["graph_id"]:
        r = call(
            "graph/request",
            graph_id=group["graph_id"],
            revision=group["revision"],
            request_id=tag,
            tasks=[dict(payload, peer_id=ids["A"])],
        )["tasks"][0]
    else:
        r = call(
            "delegate",
            child_id=ids["A"],
            request_id=tag,
            topology_revision=group["revision"],
            **payload,
        )
    print(tag, r["task_id"], flush=True)
    (folder / (tag + ".task")).write_text(r["task_id"])
    return r["task_id"]


def snapshot(tag, task):
    path = out / (tag + ".json")
    saved = json.loads(path.read_text(encoding="utf8")) if path.exists() else {}
    mapping = {v: k for k, v in ids.items()}
    with sqlite3.connect("file:data/harness.db?mode=ro", uri=True, timeout=8) as db:
        db.row_factory = sqlite3.Row
        start = db.execute(
            "select created_at from agent_tasks where id=?", (task,)
        ).fetchone()[0]
        rows = db.execute(
            """select e.seq,e.created_at,e.session_id,e.event,e.task_id,t.parent_id,t.child_id,t.status,
              p.body,m.sender_id,m.recipient_id from agent_session_events e
              left join agent_tasks t on t.id=e.task_id left join agent_payloads p on p.seq=e.seq
              left join agent_graph_messages m on m.seq=e.seq
              where e.created_at>=? and e.session_id in (?,?,?,?,?,?) order by e.seq""",
            (start, *ids.values()),
        ).fetchall()
    events = []
    prev = {r["seq"]: r.get("body") for r in saved.get("events", [])}
    for x in rows:
        if x["event"] in ("bound", "unbound"):
            continue
        events.append(
            {
                "seq": x["seq"],
                "t": round(x["created_at"] - start, 3),
                "node": mapping[x["session_id"]],
                "event": x["event"],
                "task": x["task_id"],
                "parent": mapping.get(x["parent_id"] or x["sender_id"]),
                "child": mapping.get(x["child_id"] or x["recipient_id"]),
                "body": json.loads(x["body"]) if x["body"] else prev.get(x["seq"]),
            }
        )
    saved.update(task=task, tag=tag, events=events)
    path.write_text(json.dumps(saved, ensure_ascii=False, indent=1), encoding="utf8")
    return saved


def run(top):
    if top not in LINKS:
        raise ValueError("Unknown topology")
    results = [
        out / f"DSH-{top}-{exp}-{phase}.json"
        for exp, phase in [(24, 1), (25, 1), (26, 1), (26, 2)]
    ]
    if all(
        p.exists() and "status" in json.loads(p.read_text(encoding="utf8"))
        for p in results
    ):
        print("Already complete", top)
        return
    setup(top)
    for exp, phase in [(24, 1), (25, 1), (26, 1), (26, 2)]:
        tag = f"DSH-{top}-{exp}-{phase}"
        path = out / (tag + ".json")
        if path.exists() and "status" in json.loads(path.read_text(encoding="utf8")):
            continue
        key = folder / (tag + ".task")
        draft = None
        if phase == 2:
            draft = json.loads(
                (out / (tag[:-1] + "1.json")).read_text(encoding="utf8")
            )["answer"]
        task = key.read_text() if key.exists() else issue(top, exp, phase, draft)
        while True:
            r = call("task-status", task_id=task)
            saved = snapshot(tag, task)
            if r["status"] in (
                "completed",
                "failed",
                "declined",
                "cancelled",
                "timeout",
                "queue_timeout",
                "overall_timeout",
                "needs_clarification",
            ):
                saved.update(
                    status=r["status"], answer=(r.get("result") or {}).get("output")
                )
                path.write_text(
                    json.dumps(saved, ensure_ascii=False, indent=1), encoding="utf8"
                )
                call("task-status", task_id=task, acknowledge=True)
                print(
                    tag,
                    r["status"],
                    saved["events"][-1]["t"],
                    str(saved["answer"])[:230],
                    flush=True,
                )
                break
            if r["status"] == "suspended" or r.get("hard_remaining_seconds", 600) < -10:
                raise RuntimeError(r["status"])
            time.sleep(2)
        time.sleep(3)


if __name__ == "__main__":
    run(sys.argv[1])
