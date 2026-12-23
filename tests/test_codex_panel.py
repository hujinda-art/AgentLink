import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_harness.codex_panel import CodexPanel
from agent_harness.core import Store
from agent_harness.sessions import SessionConflict, SessionExchange


class FixtureCodex:
    generation = 1

    def __init__(self, exchange):
        self.exchange = exchange
        self.configured = {}
        self.queues = {}
        self.starts = []
        self.unsubscribed = []
        self.additions = []
        self.status = {"B": "active"}

    def call(self, method, params, **_):
        if method == "account/rateLimits/read":
            return {"rateLimits": {}}
        thread = params.get("threadId")
        if method == "thread/read":
            return {"thread": {"id": thread, "name": "会话 " + thread,
                               "status": {"type": self.status.get(thread, "idle")}}}
        if method == "thread/resume":
            self.configured[thread] = params["config"]["mcp_servers.tree_sessions"]["env"]["AGENT_MCP_SESSION_TOKEN"]
            return {"thread": {"id": thread}}
        if method == "thread/unsubscribe":
            self.unsubscribed.append(thread)
            return {"status": "unsubscribed"}
        if method == "mcpServer/tool/call":
            return {"structuredContent": {"session_id": self.exchange.authenticate(self.configured[thread])}}
        if method == "thread/queue/list":
            return {"data": list(self.queues.get(thread, []))}
        if method == "thread/queue/add":
            self.additions.append(params)
            item = {"id": str(len(self.additions)), "clientUserMessageId": params["clientUserMessageId"]}
            self.queues.setdefault(thread, []).append(item)
            return {"queuedSubmission": item}
        if method == "thread/queue/delete":
            self.queues[thread].remove(next(i for i in self.queues[thread] if i["id"]==params["queuedSubmissionId"]))
            return {}
        if method == "thread/queue/start":
            self.starts.append(params)
            self.queues[thread].pop(0)
            return {"turn": {"id": "turn-b"}}
        raise AssertionError(method)


class CodexPanelTest(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(scratch) / "tree.sqlite"
        self.exchange = SessionExchange(Store(self.path).connect, stage_timeout=3)
        self.rpc = FixtureCodex(self.exchange)
        self.panel = CodexPanel(self.exchange, Path(scratch), 8000, rpc=self.rpc)

    def test_local_role_is_private_and_applied_on_next_load(self):
        group = self.panel.save_group({"root_thread": "A", "threads": ["A", "B"], "template": "star"})
        root, child = [m["session_id"] for m in group["members"]]
        with self.exchange._connect() as db:
            tokens = dict(db.execute("SELECT thread_id,token FROM codex_tree_sessions"))
        req = dict(root_id=root, revision=group["revision"], session_id=child, action="read")
        self.assertEqual(self.panel.node_config(req)["version"], 0)
        text = "核对前端布局。\n检查窄屏。"
        save = req | dict(action="save", role="审查员", prompt=text, version=0)
        with self.assertRaises(ValueError):
            self.panel.node_config(save | dict(prompt="x"*4001))
        with self.assertRaises(SessionConflict):
            self.panel.node_config(save | dict(session_id="missing"))
        with self.assertRaises(SessionConflict):
            self.panel.node_config(save | dict(revision=group["revision"] + 1))
        self.panel.node_config(save)
        with self.assertRaises(SessionConflict):
            self.panel.node_config(save)
        self.assertEqual(self.panel.node_config(req)["prompt"], text)
        self.assertNotIn("核对前端布局", str(self.panel.groups()))
        self.assertEqual(self.exchange.tree(tokens["B"])["node_role"]["prompt"], text)
        self.assertNotIn("node_role", self.exchange.tree(tokens["A"]))
        self.assertNotIn(text, self.exchange.collaboration_skill(tokens["A"])["body"])
        self.panel.node_config(save | dict(session_id=root, role="协调员", prompt="汇总本组发现"))
        self.assertIn("汇总本组发现", self.exchange.collaboration_skill(tokens["A"])["body"])
        restored = SessionExchange(Store(self.path).connect, stage_timeout=3)
        self.assertIn(text, restored.collaboration_skill(tokens["B"])["body"])
        self.panel.enable(root, True)
        self.exchange.delegate(tokens["A"], child, "check")
        task = self.exchange.claim(tokens["B"], include_skill=True)
        self.assertEqual(task["instruction"], "check")
        self.assertIn(text, task["skill"]["body"])
        self.assertNotIn("汇总本组发现", task["skill"]["body"])
        self.assertNotIn("核对前端布局", str(self.panel.tasks(root)))
        self.panel.node_config(save | dict(version=1, role="", prompt=""))
        self.assertIn(text, task["skill"]["body"])
        self.assertNotIn(text, self.exchange.collaboration_skill(tokens["B"])["body"])
        self.assertEqual(self.panel.node_config(req)["version"], 2)
        with self.assertRaises(SessionConflict):
            self.panel.node_config(save)
        self.exchange.result(tokens["B"], task["task_id"], 1, "completed", "done", stage=1)

    def test_external_session_roles_with_and_without_skill(self):
        for backend in ("deepseek-harness", "opencode"):
            with self.subTest(backend=backend):
                member = self.exchange.register(backend)
                sid, token = member["session_id"], member["token"]
                self.exchange.configure_runtime(token, backend, "test", True)
                self.exchange.worker_presence(token, "worker-lease", True)
                thread = "A" if backend == "deepseek-harness" else "B"
                group = self.panel.save_group({"root_thread":thread, "threads":[thread],
                                               "external_session_ids":[sid], "template":"star"})
                self.panel.node_config(dict(root_id=group["root_id"], revision=group["revision"],
                                            session_id=sid, action="save", role="复核员", prompt="核对数值", version=0))
                with self.exchange._connect() as db:
                    parent = db.execute("SELECT token FROM codex_tree_sessions WHERE thread_id=?", (thread,)).fetchone()[0]
                self.exchange.delegate(parent,sid,"请检查")
                use_skill = backend == "deepseek-harness"
                claimed = self.exchange.claim(token, include_skill=use_skill)
                if use_skill:
                    self.assertIn("核对数值",claimed["skill"]["body"])
                else:
                    self.assertEqual(claimed["node_role"]["prompt"],"核对数值")
                self.assertNotIn("核对数值", str(self.panel.external_sessions()))

    def test_private_role_on_graph_and_hybrid(self):
        group = self.panel.save_group({"root_thread": "A", "threads": ["A", "B", "C"], "template": "star"})
        with self.exchange._connect() as db:
            tokens = dict(db.execute("SELECT thread_id,token FROM codex_tree_sessions"))
        req = dict(root_id=group["root_id"], revision=group["revision"], action="save", version=0,
                   session_id=group["members"][1]["session_id"], role="校核", prompt="核对批号")
        self.panel.node_config(req)
        for topology in ("hybrid", "graph"):
            group = self.panel.save_group({
                "group_id": group["root_id"], "topology": topology, "threads": ["A", "B", "C"],
                "template": "custom", "revision": group["revision"],
                "links": [{"parent_id": "B", "child_id": "A"}] if topology=="hybrid" else [],
                "edges": [{"source_id":"B", "target_id":"C"}]})
            self.assertEqual(self.exchange.graph.describe(tokens["B"])["node_role"]["prompt"], "核对批号")
            self.assertNotIn("核对批号", str(self.exchange.graph.describe(tokens["C"])))
            self.assertIn("核对批号", self.exchange.collaboration_skill(tokens["B"])["body"])

    def test_node_alias_does_not_change_original(self):
        self.panel.rename_native("codex","B","前端")
        group = self.panel.save_group({"root_thread": "A", "threads": ["A", "B"], "template": "star"})
        self.assertEqual(group["members"][1]["label"], "前端")
        self.panel.rename_native("codex","B","前端复查")
        self.assertEqual(self.panel.node_names()["codex:B"],"前端复查")
        self.assertEqual(self.panel.groups()[0]["members"][1]["label"], "前端复查")
        self.assertEqual(self.panel.groups()[0]["revision"], group["revision"])

    def test_node_config_requires_strict_operator(self):
        group = self.panel.save_group({"root_thread": "A", "threads": ["A", "B"], "template": "star"})
        self.exchange.board.operator(group["root_id"],group["revision"],"open")
        req = dict(root_id=group["root_id"], session_id=group["root_id"], revision=group["revision"], action="read")
        with self.assertRaises(PermissionError):
            self.panel.node_config(req)
        with self.assertRaises(PermissionError):
            self.panel.node_config(req | dict(action="save", role="a",prompt="b",version=0))
        self.assertEqual(self.panel.node_config(req, operator=True)["version"],0)

    def test_board_listener_and_exact_obsolete_cleanup(self):
        group=self.panel.save_group({"root_thread":"A","threads":["A","B","C"],"template":"star",
                                     "desktop_root":True,"desktop_children":True})
        root=group["root_id"]
        board=self.exchange.board
        run=board.operator(root,group["revision"],"open",admin_id=root)["run_id"]
        with self.exchange._connect() as db:
            tokens=dict(db.execute("SELECT thread_id,token FROM codex_tree_sessions"))
        for i in range(2):
            board.agent(tokens["B"],"request-room",dict(run_id=run,members=[group["links"][1]["child_id"]],purpose="q",request_id=str(i)))
            expected=self.exchange.wait_events(tokens["A"],1)["expected"]
            self.panel._cycle()
            self.assertFalse(self.rpc.additions[i:])
            self.exchange._listeners.clear()
            self.panel._cycle()
            item=self.rpc.queues["A"][-1]
            item["input"]=self.rpc.additions[-1]["input"] if not i else [{"type":"text","text":"edited"}]
            if not i:
                self.rpc.queues["A"].insert(0,{"id":"user","input":[],"clientUserMessageId":"u"})
            self.assertTrue(self.exchange.claim(tokens["A"],expected=expected))
            self.panel._cycle()
            self.assertEqual([r["id"] for r in self.rpc.queues["A"]],["user","2"] if i else ["user"])

    def test_legacy_groups_default_to_claiming_once(self):
        group = self.panel.save_group({"root_thread": "A", "threads": ["A", "B"], "template": "star",
                                       "desktop_root": True, "desktop_children": True})
        root = group["root_id"]
        with self.exchange._connect() as db:
            db.execute("DELETE FROM panel_migrations WHERE name='auto_claim_by_default'")
            db.execute("UPDATE codex_tree_groups SET enabled=0 WHERE root_id=?", (root,))
        SessionExchange(Store(self.path).connect, stage_timeout=3)
        self.assertTrue(self.panel.groups()[0]["enabled"])
        self.panel.enable(root, False)
        SessionExchange(Store(self.path).connect, stage_timeout=3)
        self.assertFalse(self.panel.groups()[0]["enabled"])

    def test_codex_board_wake_uses_original_thread(self):
        group = self.panel.save_group({"root_thread":"A","threads":["A","B"],"template":"star"})
        root, child = [m["session_id"] for m in group["members"]]
        self.assertTrue(group['enabled'])
        run = self.exchange.board.operator(root,group["revision"],"open")
        with self.exchange._connect() as db:
            tokens = dict(db.execute("SELECT thread_id,token FROM codex_tree_sessions"))
        self.exchange.board.agent(tokens["A"],"publish",dict(run_id=run["run_id"],request_id="ask",
            scope="direct",section="exchange",title="ask",body="hidden-question",target_id=child,requires_reply=True))
        self.panel._cycle()
        self.panel._cycle()
        self.assertEqual(len(self.rpc.additions),1)
        self.assertEqual(self.rpc.additions[0]["threadId"],"B")
        self.assertNotIn("hidden-question",str(self.rpc.additions))
        expected = self.panel._next_task(child)
        self.assertEqual(self.exchange.claim(tokens["B"],expected=expected)["kind"],"board_wake")
        self.assertIsNone(self.panel._next_task(child))

    def test_hybrid_panel_conversion_and_codex_wake(self):
        tree = self.panel.save_group({"root_thread": "A", "threads": ["A", "B", "C"], "template": "star"})
        spec = {"group_id": tree["root_id"], "topology": "hybrid", "threads": ["A", "B", "C"],
                "template": "custom", "links": [{"parent_id": "B", "child_id": "A"}],
                "edges": [{"source_id": "B", "target_id": "C"}], "revision": tree["revision"]}
        mixed = self.panel.save_group(spec)
        self.assertEqual(mixed["topology"], "hybrid")
        self.assertEqual(self.panel.groups(), [mixed])
        a, b, c = [node["session_id"] for node in mixed["members"]]
        self.assertTrue(mixed['enabled'])
        request = {"graph_id": mixed["graph_id"], "revision": mixed["revision"], "request_id": "r1",
                   "operation": "request", "sender_id": b, "peer_id": a, "instruction": "mixed"}
        with self.assertRaises(PermissionError):
            self.panel.dispatch(request | {"sender_id": a, "peer_id": b})
        self.panel.dispatch(request)
        self.panel._cycle()
        self.assertEqual(self.rpc.additions[0]["input"][1]["name"], "hybrid-session-collaboration")
        self.assertEqual(self.panel.tasks(a)[0]["topology"], "hybrid")
        graph = self.panel.save_group(spec | {"topology": "graph", "links": [], "revision": mixed["revision"]})
        self.assertNotEqual(graph["graph_id"], mixed["graph_id"])
        self.assertEqual(graph["topology"], "graph")

    def test_claimed_desktop_interruption_releases_only_matching_leaf(self):
        group = self.panel.save_group({"root_thread":"A","threads":["A","B"],"template":"star",
                                       "desktop_root":True,"desktop_children":True})
        root = group["root_id"]
        self.panel.enable(root,True)
        req = dict(root_id=root,child_id=group["links"][0]["child_id"],workspace_access="read")
        first, second = [self.panel.dispatch(dict(req,instruction=i))["task_id"] for i in ("one","two")]
        self.panel._cycle()
        with self.exchange._connect() as db:
            tokens = dict(db.execute("SELECT thread_id,token FROM codex_tree_sessions"))
        self.rpc.queues["B"].pop()
        self.assertEqual(self.exchange.claim(tokens["B"])["task_id"],first)
        original = self.rpc.call
        turns = []
        def read(method, params, **kw):
            result = original(method, params, **kw)
            if method == "thread/read":
                result["thread"]["turns"] = turns
            return result
        self.rpc.call = read
        def cycle():
            self.panel._wake_checks.clear()
            self.panel._cycle()
            return self.exchange.task_status(tokens["A"],first)
        turns.append({"status":"failed","items":[]})
        self.assertEqual(cycle()["status"],"running")
        turns.append({"status":"inProgress","items":[{"type":"userMessage",
            "content":self.rpc.additions[0]["input"]}]})
        self.assertEqual(cycle()["status"],"running")
        turns[-1]["status"] = "interrupted"
        turns[-1]["completedAt"] = None
        self.assertEqual(cycle()["status"],"running")
        turns[-1]["completedAt"] = 1000
        self.assertEqual(cycle()["status"],"failed")
        self.assertEqual(self.exchange.claim(tokens["B"])["task_id"],second)
        self.assertEqual(cycle()["status"],"failed")
        self.assertEqual(self.exchange.task_status(tokens["A"],second)["status"],"running")

    def test_quota_before_claim_reissues_wake_once(self):
        now = 1000
        self.exchange._clock = lambda: now
        original = self.rpc.call
        def read(method, params, **kwargs):
            if method == "account/rateLimits/read":
                return {"rateLimits": {"primary": {"usedPercent": 100 if now < 1300 else 0, "resetsAt": 1300}}}
            reply = original(method, params, **kwargs)
            if method == "thread/read" and params.get("includeTurns"):
                reply["thread"]["turns"] = [{"id": "turn-b", "status": "failed",
                                            "error": {"codexErrorInfo": "usageLimitExceeded"}}]
            return reply
        self.rpc.call = read
        self.rpc.status["B"] = "idle"
        group = self.panel.save_group({"root_thread": "A", "threads": ["A", "B"], "template": "star"})
        self.panel.enable(group["root_id"], True)
        child = group["links"][0]["child_id"]
        self.panel.dispatch({"root_id": group["root_id"], "child_id": child, "instruction": "edit"})
        for _ in range(3):
            self.panel._cycle()
        self.assertEqual(len(self.rpc.additions), 1)
        self.assertEqual(self.exchange.snapshot(self.rpc.configured["B"])["presence"]["quota_probe"]["reset_at"], 1300)
        now = 1300
        self.panel._cycle()
        self.assertEqual(len(self.rpc.additions), 2)
        self.assertNotEqual(*[item["clientUserMessageId"] for item in self.rpc.additions])
        self.assertEqual(self.exchange.claim(self.rpc.configured["B"])["instruction"], "edit")

    def test_panel_resumes_quota_pause_after_refresh(self):
        group = self.panel.save_group({"root_thread": "A", "threads": ["A", "B"], "template": "star"})
        self.panel.enable(group["root_id"], True)
        self.panel._cycle()
        child = group["links"][0]["child_id"]
        self.panel.dispatch({"root_id": group["root_id"], "child_id": child, "instruction": "edit"})
        token = self.rpc.configured["B"]
        self.exchange.node_control(token, "suspend", "usage_limit_exceeded")
        member = next(m for m in self.panel.groups()[0]["members"] if m["session_id"] == child)
        self.assertEqual(member["connection"]["state"], "已暂停")
        self.panel.resume_node(group["root_id"], child, group["revision"])
        self.assertEqual(self.exchange.claim(token)["instruction"], "edit")

    def test_panel_registers_cwd_and_shows_shared_workspace_wait(self):
        original = self.rpc.call
        def read(method, params, **kwargs):
            reply = original(method, params, **kwargs)
            if method == "thread/read":
                reply["thread"]["cwd"] = str(self.path.parent)
            return reply
        self.rpc.call = read
        group = self.panel.save_group({"root_thread": "A", "threads": ["A", "B", "C"], "template": "star"})
        self.panel.enable(group["root_id"], True)
        self.panel._cycle()
        for link in group["links"]:
            self.panel.dispatch({"root_id": group["root_id"], "child_id": link["child_id"],
                                 "instruction": "edit", "workspace_access": "write"})
        first = self.exchange.claim(self.rpc.configured["B"])
        self.assertTrue(first["workspace_guarded"])
        self.assertIsNone(self.exchange.claim(self.rpc.configured["C"]))
        tasks = self.panel.tasks(group["root_id"])
        self.assertIn("workspace_busy", [t.get("wait_reason") for t in tasks])

    def test_message_wake_on_original_codex_thread(self):
        now = self.exchange._clock()
        self.exchange._clock = lambda: now
        group = self.panel.save_group({"root_thread":"A","threads":["A","B"],"template":"star",
                                       "desktop_root":True,"desktop_children":True})
        graph = self.panel.save_group({"group_id":group["root_id"],"threads":["A","B"],
            "topology":"graph","template":"mesh","revision":group["revision"]})
        self.assertTrue(graph["enabled"])
        with self.exchange._connect() as db:
            tokens = dict(db.execute("SELECT thread_id, token FROM codex_tree_sessions"))
        receiver = self.exchange.authenticate(tokens["B"])
        self.exchange.graph.send(tokens["A"], graph["graph_id"], graph["revision"],
                                 "send", "secret-payload", peer_id=receiver)
        self.rpc.status["B"] = "idle"
        with patch.object(self.panel, "_open_desktop_thread") as activate:
            self.panel._cycle()
            now += 16
            self.panel._cycle()
            now += 35
            self.panel._cycle()
            activate.assert_called_once_with("B")
        self.assertEqual([x["threadId"] for x in self.rpc.additions], ["B"])
        prompt = self.rpc.additions[0]["input"][0]["text"]
        self.assertIn("禁止 return_task", prompt)
        self.assertNotIn("secret-payload", prompt)
        expected = self.panel._next_task(receiver)
        self.assertIn(expected["task_id"], prompt)
        self.assertEqual(self.exchange.claim(tokens["B"], expected=expected)["kind"], "message_wake")
        self.assertIsNone(self.panel._next_task(receiver))

    def test_graph_switch_and_deliver_to_first_peer(self):
        original = self.panel.save_group({"root_thread": "A", "threads": ["A", "B", "C"], "template": "star"})
        graph = self.panel.save_group({"group_id": original["root_id"], "threads": ["A", "B", "C"],
                                      "topology": "graph", "template": "mesh", "revision": original["revision"]})
        self.assertEqual(len(graph["edges"]), 3)
        self.assertEqual(graph["links"], [])
        self.assertTrue(graph['enabled'])
        a, b, c = [member["session_id"] for member in graph["members"]]
        self.assertEqual(a, graph["root_id"])
        request = {"operation": "request", "graph_id": graph["graph_id"], "sender_id": c, "peer_id": a,
                   "instruction": "work", "revision": graph["revision"], "request_id": "request"}
        receipt = self.panel.dispatch(request)
        self.assertEqual(self.panel.tasks(a)[0]["requester_id"], c)
        self.panel._cycle()
        self.assertEqual(self.rpc.additions[0]["threadId"], "A")
        self.assertEqual(self.rpc.additions[0]["input"][1]["name"], "graph-session-collaboration")
        self.assertIn(receipt["tasks"][0]["task_id"], self.rpc.additions[0]["input"][0]["text"])
        with self.exchange._connect() as db:
            token = db.execute("SELECT token FROM codex_tree_sessions WHERE session_id=?", (a,)).fetchone()[0]
        claim = self.exchange.claim(token)
        reverted = {"group_id": a, "root_thread": "B", "threads": ["A", "B", "C"], "topology": "tree",
                    "template": "chain", "revision": graph["revision"]}
        with self.assertRaises(SessionConflict):
            self.panel.save_group(reverted)
        self.exchange.result(token, claim["task_id"], 1, "completed", "ok")
        self.assertEqual(self.panel.acknowledge({"root_id": a, "graph_id": graph["graph_id"],
                                                "task_id": claim["task_id"]})["result"]["output"], "ok")
        tree = self.panel.save_group(reverted)
        self.assertEqual(tree["root_id"], b)
        self.assertEqual(tree["topology"], "tree")
        self.assertEqual(len(tree["links"]), 2)
        self.assertEqual(self.panel.groups(), [tree])
        with self.assertRaises(PermissionError):
            self.panel.dispatch(request)

    def test_external_root_independent_middle_and_panel_receipts(self):
        nodes = [self.exchange.register(label) for label in "ABC"]
        a, b, c = [node["session_id"] for node in nodes]
        ta, tb, tc = [node["token"] for node in nodes]
        for index, token in enumerate((ta, tb, tc)):
            self.exchange.configure_runtime(token, "opencode" if index else "deepseek-harness", "test", True)
            self.exchange.worker_presence(token, "worker-lease", True)
        spec = {"root_key": "external:" + a, "threads": [], "external_session_ids": [c, b, a],
                "member_order": ["external:" + key for key in [a, b, c]], "template": "chain"}
        group = self.panel.save_group(spec)
        self.assertEqual(group["root_id"], a)
        self.assertEqual(self.panel.groups(), [group])
        info = self.exchange.snapshot(tb, include_tree=True)
        self.assertEqual(info["parent_id"], a)
        self.assertFalse(info["can_manage_tree"])
        self.assertEqual(info["tree"]["root_id"], a)
        with self.assertRaises(PermissionError):
            self.exchange.configure_tree(tb, "star", [], [], group["revision"])
        job = self.exchange.delegate(tb, c, "用户独立问题", binding_id=info["children"][0]["id"],
                                     topology_revision=info["topology_revision"])
        task = self.exchange.claim(tc)
        self.assertEqual(task["task_id"], job["task_id"])
        self.exchange.result(tc, task["task_id"], 1, "completed", "独立回答")
        self.assertEqual(self.exchange.task_status(tb, task["task_id"], acknowledge=True)["result"]["output"], "独立回答")
        self.assertEqual(self.panel.tasks(a), [])
        with self.assertRaises(PermissionError):
            self.panel.dispatch({"root_id": b, "child_id": c, "instruction": "假冒根"})
        direct = self.panel.dispatch({"root_id": a, "child_id": b, "instruction": "用户面板派单"})
        self.assertEqual(self.exchange.claim(tb)["task_id"], direct["task_id"])
        self.exchange.result(tb, direct["task_id"], 1, "completed", "回包")
        self.assertEqual(self.panel.acknowledge({"root_id": a, "task_id": direct["task_id"]})["result"]["output"], "回包")
        changed = self.exchange.configure_tree(ta, "star", [], [], group["revision"])
        self.assertEqual(len([link for link in changed["links"] if link["parent_id"] == a]), 2)

    def test_opencode_root_with_codex_child(self):
        node = self.exchange.register("OpenCode")
        self.exchange.configure_runtime(node["token"], "opencode", "test", True)
        root = node["session_id"]
        spec = {"root_key": "external:" + root, "threads": ["A"], "external_session_ids": [root],
                "template": "star", "desktop_children": True}
        with self.assertRaises(ValueError):
            self.panel.save_group(spec | {"root_key": "external:unknown"})
        group = self.panel.save_group(spec)
        self.assertEqual(group["root_id"], root)
        self.panel.enable(root, True)
        child = group["members"][1]["session_id"]
        self.exchange.delegate(node["token"], child, "检查")
        self.panel._cycle()
        self.assertEqual(self.rpc.additions[0]["threadId"], "A")

    def test_graph_can_connect_only_external_sessions_and_remove_first(self):
        sessions = [self.exchange.register("external " + label) for label in "ABC"]
        for node in sessions:
            self.exchange.configure_runtime(node["token"], "opencode", "model", True)
        ids = [node["session_id"] for node in sessions]
        group = self.panel.save_group({"topology": "graph", "template": "ring", "threads": [],
                                       "external_session_ids": ids, "manager": "external:" + ids[1]})
        self.assertTrue(self.exchange.graph.describe(sessions[1]["token"])["can_manage_graph"])
        self.assertEqual(self.panel.groups(), [group])
        sent = self.panel.dispatch({"operation": "broadcast", "graph_id": group["graph_id"], "sender_id": ids[1],
                                    "request_id": "broadcast", "instruction": "notice", "revision": 1})
        self.assertCountEqual(sent["recipients"], [ids[0], ids[2]])
        updated = self.panel.save_group({"group_id": group["root_id"], "topology": "graph",
                                         "template": "mesh", "threads": [], "external_session_ids": ids[1:],
                                         "revision": group["revision"]})
        self.assertEqual(updated["root_id"], ids[1])
        self.assertEqual(updated["graph_id"], group["graph_id"])
        self.assertIsNone(self.exchange.tree(sessions[0]["token"]))
        self.assertEqual(self.panel.groups(), [updated])
        self.panel.unlink(ids[1], updated["revision"])
        self.assertEqual(self.panel.groups(), [])

    def test_deepseek_history_paginates_without_probing_writers(self):
        catalog = self.panel.dsh_desktop
        catalog.home = self.path.parent
        storage = catalog.home / "storages"
        storage.mkdir()
        ids = [f"session-{index}" for index in range(42)]
        index = {"tables": {"workspaces": {"workspace": {
            "path": str(self.path.parent), "sessionIds": ids,
        }}}, "global": {"archivedSessionIds": [ids[0]]}}
        (storage / "workspace.json").write_text(json.dumps(index), encoding="utf-8")
        with (patch("agent_harness.dsh_desktop.find_conversation_log", return_value=self.path),
              patch("agent_harness.dsh_desktop.writer_status", return_value="busy") as writer,
              patch.object(catalog, "_metadata", side_effect=lambda native, _: {"title": "标题 " + native})):
            first = self.panel.history("dsh", "标题", None)
            self.assertEqual(len(first["sessions"]), 40)
            self.assertEqual(first["next_cursor"], "40")
            second = self.panel.history("dsh", "标题", first["next_cursor"])
            self.assertEqual([card["native_session_id"] for card in second["sessions"]], [ids[-1]])
            writer.assert_not_called()
            visible = self.panel.dsh_desktop_sessions([ids[-1]])
            self.assertEqual([card["writer"] for card in visible], ["busy"])
            writer.assert_called_once()
        self.assertEqual(self.panel.external_sessions(), [])

    def test_opencode_history_preserves_native_id_and_normalizes_timestamps(self):
        with patch("tree_node_opencode.history_catalog._client") as client:
            client.return_value.request.return_value = {"data": [{
                "id": "ses_native", "title": "原会话", "location": {"directory": "工作区"},
                "time": {"updated": 1796542224252},
            }]}
            self.assertEqual(self.panel.history("opencode", "原会话", None), {
                "sessions": [{"native_session_id": "ses_native", "title": "原会话", "workspace": "工作区",
                              "updated_at": 1796542224.252}], "next_cursor": None,
            })
        self.assertEqual(self.panel.external_sessions(), [])

    def test_session_titles_read_originals_without_changing_group_labels(self):
        group = self.panel.save_group({"root_thread": "A", "threads": ["A", "B"], "template": "star"})
        with patch.object(self.rpc, "call", return_value={"thread": {"id": "A", "name": "更新的 Codex 标题"}}):
            self.assertEqual(self.panel.session_titles("codex", ["A"]), {"A": "更新的 Codex 标题"})
        with (patch("agent_harness.codex_panel.discover_service", return_value={"present": True}),
              patch("agent_harness.codex_panel.OpenCodeClient.from_service") as factory):
            factory.return_value.get_session.return_value = {"id": "ses_a", "title": "更新的 OpenCode 标题"}
            self.assertEqual(self.panel.session_titles("opencode", ["ses_a"]), {"ses_a": "更新的 OpenCode 标题"})
        with patch.object(self.panel.dsh_desktop, "list", return_value=[{"native_session_id": "dsh-a", "title": "更新的 DeepSeek 标题"}]) as catalog:
            self.assertEqual(self.panel.session_titles("dsh", ["dsh-a"]), {"dsh-a": "更新的 DeepSeek 标题"})
            catalog.assert_called_once_with({"dsh-a"}, check_writer=False)
        self.assertEqual(self.panel.groups(), [group])

    def test_opencode_prepare_reuses_identity_and_keeps_sessions_separate(self):
        with (patch("agent_harness.codex_panel.discover_service", return_value={"present": True}),
              patch("agent_harness.codex_panel.OpenCodeClient.from_service") as factory):
            client = factory.return_value
            client.tree_plugin_active.return_value = True
            client.get_session.side_effect = lambda native: {
                "id": native, "title": "OpenCode 原会话", "location": {"directory": str(self.path.parent)},
                "model": {"providerID": "provider", "id": "model"},
            }
            first = self.panel.prepare_opencode("ses_alpha")
            second = self.panel.prepare_opencode("ses_beta")
            self.assertEqual(self.panel.prepare_opencode("ses_alpha"), first)
            self.assertNotEqual(first, second)
            registered = self.panel.external_sessions()
            self.assertEqual({node["native_session_id"]: node["session_id"] for node in registered}, {
                "ses_alpha": first["session_id"], "ses_beta": second["session_id"],
            })
            for node in registered:
                self.assertNotIn("token", node)
                path = self.path.parent / "data" / "tree-node-opencode" / f"desktop-{node['session_id']}.json"
                saved = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(saved["opencode"]["session_id"], node["native_session_id"])
                self.assertEqual(self.exchange.authenticate(saved["tree"]["token"]), node["session_id"])

    def test_custom_tree_is_atomic_and_survives_reopen(self):
        request = {"root_thread": "A", "threads": ["A", "B", "C"], "template": "custom"}
        with self.assertRaises(ValueError):
            self.panel.save_group(request | {"links": [
                {"parent_id": "B", "child_id": "C"}, {"parent_id": "C", "child_id": "B"},
            ]})
        with self.exchange._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM codex_tree_sessions").fetchone()[0], 0)
        group = self.panel.save_group(request | {"links": [
            {"parent_id": "A", "child_id": "B"}, {"parent_id": "B", "child_id": "C"},
        ]})
        restarted = SessionExchange(Store(self.path).connect, stage_timeout=3)
        reopened = CodexPanel(restarted, Path("."), 8000, rpc=self.rpc)
        self.assertEqual(reopened.groups(), [group])
        self.assertEqual({node["thread_id"] for node in group["members"]}, {"A", "B", "C"})
        self.assertFalse(any("token" in node for node in group["members"]))
        reopened.unlink(group["root_id"], group["revision"])
        self.assertEqual(reopened.groups(), [])

    def test_queue_waits_for_idle_and_wakes_only_the_matching_stage(self):
        group = self.panel.save_group({"root_thread": "A", "threads": ["A", "B"], "template": "star"})
        root = group["root_id"]
        child = group["links"][0]["child_id"]
        self.panel.enable(root, True)
        first = self.panel.dispatch({"root_id": root, "child_id": child, "revision": group["revision"],
                                     "instruction": "inspect the original conversation", "request_id": "first"})
        second = self.panel.dispatch({"root_id": root, "child_id": child, "revision": group["revision"],
                                      "instruction": "a later task", "request_id": "second"})
        self.panel._cycle()
        self.panel._cycle()
        self.assertEqual(len(self.rpc.additions), 1)
        self.assertEqual(self.rpc.starts, [])
        self.assertEqual(self.rpc.additions[0]["input"][1]["name"], "tree-session-collaboration")
        self.assertNotEqual(self.rpc.configured["A"], self.rpc.configured["B"])
        self.assertIn(first["task_id"], self.rpc.additions[0]["input"][0]["text"])
        self.rpc.status["B"] = "idle"
        self.panel._cycle()
        self.panel._cycle()
        self.assertEqual(len(self.rpc.starts), 1)
        token = self.rpc.configured["B"]
        expected = {"task_id": first["task_id"], "attempt": 1, "stage": 1}
        self.panel.enable(root, False)
        self.assertIsNone(self.exchange.claim(token, expected=expected))
        self.panel.enable(root, True)
        claimed = self.exchange.claim(token, expected=expected)
        self.assertEqual(claimed["task_id"], first["task_id"])
        self.exchange.result(token, first["task_id"], 1, "completed", "first result")
        self.assertIsNone(self.exchange.claim(token, expected=expected))
        self.assertEqual(self.exchange.claim(token)["task_id"], second["task_id"])

    def test_desktop_activation_only_once_for_idle_head_across_restart(self):
        now = self.exchange._clock()
        self.exchange._clock = lambda: now
        group = self.panel.save_group({"root_thread": "A", "threads": ["A", "B"], "template": "star",
                                       "desktop_root": True, "desktop_children": True})
        self.panel.dispatch({"root_id": group["root_id"], "child_id": group["links"][0]["child_id"],
                             "instruction": "test"})
        with patch.object(CodexPanel, "_open_desktop_thread") as activate:
            self.panel._cycle()
            now += 16
            self.panel._cycle()  # active user turn
            self.rpc.status["B"] = "notLoaded"
            self.rpc.queues["B"].insert(0, {"id": "user", "clientUserMessageId": "user"})
            now += 16
            self.panel._cycle()
            self.rpc.queues["B"].pop(0)
            self.panel._cycle()
            activate.assert_not_called()
            now += 16
            self.panel._cycle()
            activate.assert_called_once_with("B")
            restarted = CodexPanel(self.exchange, self.path.parent, 8000, rpc=self.rpc)
            restarted._cycle()
            now += 35
            restarted._cycle()
            activate.assert_called_once_with("B")
            self.assertEqual(restarted._status["B"]["state"], "等待桌面领取")
        self.assertEqual(len(self.rpc.additions), 1)
        self.assertFalse(self.rpc.starts or self.rpc.configured)

    def test_desktop_board_activation_and_manual_fallback(self):
        now = self.exchange._clock()
        self.exchange._clock = lambda: now
        group = self.panel.save_group({"root_thread":"A", "threads":["A","B"], "template":"star",
                                       "desktop_root":True, "desktop_children":True})
        run = self.exchange.board.operator(group["root_id"], group["revision"], "open")
        with self.exchange._connect() as db:
            tokens = dict(db.execute("SELECT thread_id,token FROM codex_tree_sessions"))
        child = group["links"][0]["child_id"]
        self.exchange.board.agent(tokens["A"], "publish", dict(run_id=run["run_id"], request_id="ask",
            scope="direct", section="exchange", title="ask", body="secret", target_id=child, requires_reply=True))
        self.rpc.status["B"] = "idle"
        with patch.object(self.panel, "_open_desktop_thread", side_effect=OSError("unavailable")) as activate:
            self.panel._cycle()
            now += 16
            self.panel._cycle()
            self.assertIn("手动打开", self.panel._status["B"]["error"])
            now += 35
            self.panel._cycle()
            activate.assert_called_once_with("B")
        self.assertEqual(len(self.rpc.additions), 1)
        self.assertEqual(self.exchange.claim(tokens["B"], expected=self.panel._next_task(child))["kind"], "board_wake")

    def test_desktop_protocol_only_opens_thread_uuid(self):
        thread = "01234567-89ab-cdef-0123-456789abcdef"
        with patch("agent_harness.codex_panel.os.startfile", create=True) as launch, patch.dict(
                "os.environ", {"AGENT_CODEX_DESKTOP_ACTIVATE": "1"}):
            CodexPanel._open_desktop_thread(thread)
            with self.assertRaises(ValueError):
                CodexPanel._open_desktop_thread(thread + "?redirect=other")
            with patch.dict("os.environ", {"AGENT_CODEX_DESKTOP_ACTIVATE": "0"}), self.assertRaises(OSError):
                CodexPanel._open_desktop_thread(thread)
            launch.assert_called_once_with("codex://threads/" + thread)

    def test_desktop_retries_only_finished_unclaimed_wakes_and_caps_retries(self):
        group = self.panel.save_group({"root_thread": "A", "threads": ["A", "B"], "template": "star",
                                       "desktop_root": True, "desktop_children": True})
        root = group["root_id"]
        self.panel.enable(root, True)
        self.panel.dispatch({"root_id": root, "child_id": group["links"][0]["child_id"], "instruction": "test"})
        self.panel._cycle()
        original = self.rpc.call
        turns = []

        def read(method, params, **kwargs):
            if method == "thread/read" and params.get("includeTurns"):
                return {"thread": {"status": {"type": "idle"}, "turns": turns}}
            return original(method, params, **kwargs)

        self.rpc.call = read
        for iteration in range(3):
            self.panel._cycle()
            self.assertEqual(len(self.rpc.additions), iteration + 1)
            self.rpc.queues["B"].pop()
            self.panel._cycle()
            self.assertEqual(len(self.rpc.additions), iteration + 1)
            text = self.rpc.additions[-1]["input"][0]["text"]
            turns.append({"status": "completed", "items": [{"type": "userMessage",
                           "content": [{"type": "text", "text": text}]}]})
            self.panel._wake_checks.clear()
            self.panel._cycle()
        self.assertEqual(len({r["clientUserMessageId"] for r in self.rpc.additions}), 3)
        self.assertEqual(self.panel.tasks(root)[0]["attempt"], 0)
        self.assertEqual(self.panel._status["B"]["state"], "需要检查")

    def test_cannot_remove_or_unlink_paused_tree_member(self):
        spec = {"root_thread": "A", "threads": ["A", "B", "C"], "template": "chain"}
        group = self.panel.save_group(spec)
        root = group["root_id"]
        self.panel.enable(root, True)
        self.panel._cycle()
        self.panel.dispatch({"root_id": root, "child_id": group["links"][0]["child_id"], "instruction": "test"})
        b = self.rpc.configured["B"]
        task = self.exchange.claim(b)
        self.exchange.wait_task_updates(b, {k: task[k] for k in ("task_id", "attempt", "stage")})
        with self.assertRaises(SessionConflict):
            self.panel.save_group(spec | {"threads": ["A", "C"], "revision": group["revision"]})
        with self.assertRaises(SessionConflict):
            self.panel.unlink(root, group["revision"])
        self.assertEqual(self.panel.tasks(root)[0]["status"], "waiting_subtask")

    def test_desktop_root_keeps_its_writer_and_children_still_attach(self):
        request = {"root_thread": "A", "threads": ["A", "B"], "template": "star"}
        group = self.panel.save_group(request)
        root = group["root_id"]
        self.panel.enable(root, True)
        self.panel._cycle()
        self.rpc.status["A"] = "active"
        desktop = self.panel.save_group(request | {"revision": group["revision"], "desktop_root": True})
        self.assertGreater(desktop["revision"], group["revision"])
        self.panel._cycle()
        self.assertEqual(self.rpc.unsubscribed, [])
        self.rpc.status["A"] = "idle"
        self.panel._cycle()
        self.assertEqual(self.rpc.unsubscribed, ["A"])
        self.assertNotIn("A", self.panel._attached)
        self.assertIn("B", self.panel._attached)
        with self.assertRaisesRegex(SessionConflict, "释放写入权"):
            self.panel.send_to_root({"root_id": root, "instruction": "wait for unload", "request_id": "handoff"})
        del self.rpc.configured["A"]
        self.rpc.status["A"] = "notLoaded"
        self.panel._cycle()
        self.assertNotIn("A", self.rpc.configured)
        result = self.panel.send_to_root({"root_id": root, "instruction": "delegate after current turn", "request_id": "root"})
        self.assertEqual(result["status"], "queued")
        self.assertEqual(self.rpc.additions[-1]["threadId"], "A")

    def test_desktop_child_receives_user_input_and_tree_wake_without_starting_another_writer(self):
        group = self.panel.save_group({"root_thread": "A", "threads": ["A", "B"], "template": "star",
                                       "desktop_root": True, "desktop_children": True})
        root = group["root_id"]
        child = group["links"][0]["child_id"]
        self.panel.enable(root, True)
        self.panel.queue_user_message({"root_id": root, "session_id": child, "instruction": "first user message",
                                       "request_id": "user-first"})
        task = self.panel.dispatch({"root_id": root, "child_id": child, "revision": group["revision"],
                                    "instruction": "tree task"})
        self.panel._cycle()
        self.panel._cycle()
        self.panel.queue_user_message({"root_id": root, "session_id": child, "instruction": "second user message",
                                       "request_id": "user-second"})
        self.assertEqual([event["threadId"] for event in self.rpc.additions], ["B", "B", "B"])
        messages = [event["input"][0]["text"] for event in self.rpc.additions]
        self.assertEqual((messages[0], messages[2]), ("first user message", "second user message"))
        self.assertIn(task["task_id"], messages[1])
        self.assertNotIn("tree task", messages[1])
        self.assertFalse(self.rpc.configured)
        self.assertFalse(self.rpc.starts)
        self.assertEqual(self.panel.tasks(root)[0]["attempt"], 0)
        wake = self.rpc.queues["B"].pop(1)
        self.panel.enable(root, False)
        with self.exchange._connect() as db:
            token = db.execute("SELECT token FROM codex_tree_sessions WHERE thread_id='B'").fetchone()["token"]
        self.assertIsNone(self.exchange.claim(token, expected={"task_id": task["task_id"], "attempt": 1, "stage": 1}))
        self.panel.enable(root, True)
        self.panel._cycle()
        self.panel._cycle()
        self.assertEqual(len(self.rpc.additions), 4)
        self.assertEqual(self.rpc.additions[-1]["clientUserMessageId"], wake["clientUserMessageId"])

    def test_external_worker_joins_existing_panel_group_and_receives_a_task(self):
        request = {"root_thread": "A", "threads": ["A", "B"], "template": "star", "desktop_root": True}
        original = self.panel.save_group(request)
        external = self.exchange.register("DeepSeek")
        token, session = external["token"], external["session_id"]
        conversation = {"workspace": "workspace/board", "session_id": "dsh-original-thread"}
        self.exchange.configure_runtime(token, "deepseek-harness", "flash", True, conversation=conversation)
        self.exchange.configure_runtime(token, "deepseek-harness", "flash", True)
        self.exchange.worker_presence(token, "worker-lease", True)
        [card] = self.panel.external_sessions()
        self.assertEqual(card["session_id"], session)
        self.assertEqual(card["presence"]["status"], "online")
        self.assertEqual((card["workspace"], card["native_session_id"]), tuple(conversation.values()))
        self.assertNotIn("token", card)
        group = self.panel.save_group(request | {"revision": original["revision"],
                                                 "external_session_ids": [session]})
        root = group["root_id"]
        self.assertEqual(root, original["root_id"])
        self.assertGreater(group["revision"], original["revision"])
        self.assertTrue(all(link in group["links"] for link in original["links"]))
        self.assertEqual(group["members"][-1], {"session_id": session, "label": "DeepSeek", "thread_id": None,
                                               "connection": {"state": "在线"}})
        self.panel.rename_external(session, "棋盘界面检查")
        updated = self.panel.groups()[0]
        self.assertEqual(updated["revision"], group["revision"])
        self.assertEqual(updated["members"][-1]["label"], "棋盘界面检查")
        with self.assertRaisesRegex(ValueError, "未找到可编辑的外部节点"):
            self.panel.rename_external(root, "不能重名")
        task = self.panel.dispatch({"root_id": root, "child_id": session, "instruction": "check a marker",
                                    "revision": group["revision"]})
        claim = self.exchange.claim(token)
        self.assertEqual(claim["task_id"], task["task_id"])
        self.exchange.result(token, claim["task_id"], claim["attempt"], "completed", "external marker")
        self.assertEqual(self.panel.tasks(root)[0]["result"], {"output": "external marker"})
        with self.assertRaisesRegex(SessionConflict, "另一个协作组"):
            self.panel.save_group({"root_thread": "C", "threads": ["C"], "template": "star",
                                   "external_session_ids": [session]})
        removed = self.panel.save_group(request | {"revision": group["revision"], "external_session_ids": []})
        self.assertEqual(removed["links"], original["links"])
        self.assertIsNone(self.exchange.tree(token))
        self.assertEqual(self.panel.tasks(root)[0]["result"], {"output": "external marker"})

    def test_one_codex_root_and_one_external_member_can_form_a_custom_tree(self):
        external = self.exchange.register("DeepSeek")
        session = external["session_id"]
        request = {"root_thread": "A", "threads": ["A"], "template": "custom", "external_session_ids": [session],
                   "links": [{"parent_id": "A", "child_id": "external:" + session}]}
        with self.assertRaisesRegex(ValueError, "未登记或未开放发现"):
            self.panel.save_group(request)
        self.exchange.configure_runtime(external["token"], "deepseek-harness", "", True)
        group = self.panel.save_group(request)
        self.assertEqual(group["links"], [{"parent_id": group["root_id"], "child_id": session}])

    def test_existing_group_can_add_a_codex_thread_without_changing_other_bindings(self):
        request = {"root_thread": "A", "threads": ["A", "B"], "template": "star", "desktop_root": True}
        group = self.panel.save_group(request)
        other = self.panel.save_group({"root_thread": "D", "threads": ["D", "E"], "template": "star"})
        edit = request | {"revision": group["revision"]}
        with self.assertRaisesRegex(SessionConflict, "另一个协作组"):
            self.panel.save_group(edit | {"threads": ["A", "B", "E"]})
        self.assertCountEqual(self.panel.groups(), [group, other])

        updated = self.panel.save_group(edit | {"threads": ["A", "B", "C"]})
        self.assertEqual(updated["root_id"], group["root_id"])
        self.assertGreater(updated["revision"], group["revision"])
        self.assertEqual([node["thread_id"] for node in updated["members"]], ["A", "B", "C"])
        self.assertIn(group["links"][0], updated["links"])
        self.assertEqual(updated["links"][-1], {"parent_id": group["root_id"],
                                                "child_id": updated["members"][-1]["session_id"]})

    def test_last_external_child_can_be_removed_from_an_existing_group(self):
        external = self.exchange.register("DeepSeek")
        self.exchange.configure_runtime(external["token"], "deepseek-harness", "", True)
        request = {"root_thread": "A", "threads": ["A"], "template": "star"}
        with self.assertRaisesRegex(ValueError, "至少需要一个下级"):
            self.panel.save_group(request)
        group = self.panel.save_group(request | {"external_session_ids": [external["session_id"]]})
        removed = self.panel.save_group(request | {"revision": group["revision"], "external_session_ids": []})
        self.assertEqual(removed["members"], group["members"][:1])
        self.assertEqual(removed["links"], [])
        self.assertEqual(self.panel.groups(), [removed])
        self.assertIsNone(self.exchange.tree(external["token"]))

    def test_removing_codex_child_cancels_queued_work_and_releases_writer_after_current_round(self):
        request = {"root_thread": "A", "threads": ["A", "B"], "template": "star"}
        group = self.panel.save_group(request)
        root = group["root_id"]
        child = group["links"][0]["child_id"]
        self.panel.enable(root, True)
        self.panel._cycle()
        task = self.panel.dispatch({"root_id": root, "child_id": child, "instruction": "already running"})
        token = self.rpc.configured["B"]
        started = self.exchange.claim(token)
        queued = self.panel.dispatch({"root_id": root, "child_id": child, "instruction": "still queued"})

        removed = self.panel.save_group(request | {"threads": ["A"], "revision": group["revision"]})
        self.assertEqual([member["session_id"] for member in removed["members"]], [root])
        self.assertEqual(removed["links"], [])
        self.panel._cycle()
        self.assertEqual(self.rpc.unsubscribed, [])
        self.assertEqual(started["task_id"], task["task_id"])
        self.exchange.result(token, started["task_id"], started["attempt"], "completed", "finished")
        statuses = {item["task_id"]: item["status"] for item in self.panel.tasks(root)}
        self.assertEqual(statuses, {task["task_id"]: "completed", queued["task_id"]: "cancelled"})
        self.rpc.status["B"] = "idle"
        self.panel._cycle()
        self.assertEqual(self.rpc.unsubscribed, ["B"])
        self.rpc.status["B"] = "notLoaded"
        self.panel._cycle()
        self.assertNotIn("B", self.panel._resumed)

    def test_desktop_catalog_is_read_only_until_a_conversation_is_selected(self):
        workspace = str(self.path.parent)
        busy = {"native_session_id": "dsh-original", "workspace": workspace, "title": "Original",
                "writer": "busy", "available": True}
        missing = {"native_session_id": "dsh-missing", "workspace": workspace, "writer": "unknown", "available": False}
        with patch.object(self.panel.dsh_desktop, "list", return_value=[busy, missing]):
            self.assertEqual(self.panel.dsh_desktop_sessions(), [busy, missing])
            self.assertEqual(self.panel.external_sessions(), [])
            with self.assertRaisesRegex(ValueError, "原会话文件"):
                self.panel.prepare_dsh_desktop(missing["native_session_id"])
            prepared = self.panel.prepare_dsh_desktop(busy["native_session_id"])
            self.assertEqual(self.panel.prepare_dsh_desktop(busy["native_session_id"]), prepared)
            session = prepared["session_id"]
            [node] = self.panel.external_sessions()
            self.assertEqual(node["presence"]["status"], "unknown")
            state_path = self.panel.external_launcher.directory / f"desktop-{session}.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["dsh"], {"session_id": busy["native_session_id"], "cwd": workspace,
                                            "require_existing_session": True, "desktop_native": True})
            group = self.panel.save_group({"root_thread": "A", "threads": ["A"], "template": "star",
                                           "external_session_ids": [session]})
            desktop = self.panel.dsh_desktop_sessions()[0]
            self.assertEqual(desktop, busy | {
                "session_id": session, "root_id": group["root_id"], "bound": 0,
                "presence": node["presence"], "launch": None,
            })

    def test_start_external_requires_matching_state_and_deduplicates_launch(self):
        child = self.exchange.register("DeepSeek")
        session, token = child["session_id"], child["token"]
        workspace = str(self.path.parent)
        meta = {"workspace": workspace, "session_id": "real-session", "title": "Review board"}
        self.exchange.configure_runtime(token, "deepseek-harness", "", True, conversation=meta)
        self.exchange.configure_runtime(token, "deepseek-harness", "", True,
                                        conversation={"workspace": workspace, "session_id": "real-session"})
        [node] = self.panel.external_sessions()
        self.assertEqual(node["native_title"], "Review board")
        self.assertIsNone(node["launch"])
        self.assertNotIn("token_hash", node)
        path = self.path.parent / "data" / "tree-node-dsh" / "state.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"tree": {"session_id": session, "token": "wrong"}}), encoding="utf-8")
        with patch.object(self.panel.dsh_desktop, "list", return_value=[]), self.assertRaisesRegex(ValueError, "桌面对话"):
            self.panel.start_external(session)
        self.enterContext(patch.object(self.panel.dsh_desktop, "list", return_value=[{
            "native_session_id": "real-session", "available": True,
        }]))
        with self.assertRaisesRegex(ValueError, "本机状态文件"):
            self.panel.start_external(session)
        path.write_text(json.dumps({"tree": child}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "严格恢复原会话"):
            self.panel.start_external(session)
        path.write_text(json.dumps({"tree": child, "dsh": {"session_id": "real-session", "cwd": workspace,
                                                            "require_existing_session": True}}), encoding="utf-8")
        with patch("agent_harness.external_worker.subprocess.Popen") as spawn:
            spawn.return_value.poll.return_value = None
            self.assertEqual(self.panel.start_external(session)["status"], "starting")
            self.assertEqual(self.panel.start_external(session)["status"], "starting")
            spawn.assert_called_once()
            argv = spawn.call_args.args[0]
            self.assertIn(str(path), argv)
            self.assertIn("reject", argv)
            self.assertNotIn(token, argv)
        self.exchange.worker_presence(token, "lease", True)
        self.assertEqual(self.panel.start_external(session)["status"], "online")
        self.assertNotIn("launch", self.panel.external_sessions()[0])
