import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from http.server import ThreadingHTTPServer
from importlib.util import find_spec
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from agent_harness.codex_panel import CodexPanel
from agent_harness.core import Harness, Store
from agent_harness.server import make_handler
from agent_sessions.client import SessionClient, SessionRequestError


PROJECT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(find_spec("mcp"), "install requirements-mcp.txt to test stdio")
class MCPIntegrationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.start_host()

    def start_host(self):
        class FixtureModel:
            backend = "fixture"

            def answer(self, role, question):
                return "collaboration result"

        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Path(scratch) / "test.db"
        with patch.dict("os.environ", {"AGENT_SESSION_INBOX_CAPACITY": "2"}):
            self.harness = Harness(Store(self.database), FixtureModel(), mode="multi")
        self.addCleanup(self.harness.close)
        self.http = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.harness)))
        self.port = self.http.server_port
        thread = Thread(target=self.http.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.http.shutdown)

    @asynccontextmanager
    async def connect(self, token="", *, legacy=False, harness="python", desktop=False):
        from mcp.client import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        args = [str(PROJECT / "agent_mcp.py"), "--port", str(self.port), "--harness", harness]
        if desktop:
            args.append("--desktop-root")
        params = StdioServerParameters(
            command=sys.executable,
            args=args,
            env={"AGENT_MCP_SESSION_TOKEN": token, "AGENT_DB_PATH": str(self.database)},
        )
        async with stdio_client(params) as (receive, send):
            async with ClientSession(receive, send, read_timeout_seconds=10) as session:
                if legacy:
                    await session.initialize()
                else:
                    await session.discover()
                yield session

    async def test_strict_board_over_stdio_and_http(self):
        host = self.harness.sessions
        a, b, c = [host.register(label) for label in "ABC"]
        host.create_tree(a["token"], [b["token"], c["token"]], "star")
        policy = host.board.operator(a["session_id"], 1, "open")
        run = {"run_id": policy["run_id"]}
        async with self.connect(a["token"], harness="codex") as mcp:
            async def call(name, **args):
                response = await mcp.call_tool(name, args)
                self.assertFalse(response.is_error, response.content)
                return response.structured_content

            self.assertEqual((await call("board_overview"))["run_id"], run["run_id"])
            self.assertEqual((await call("get_tree"))["board"]["run_id"], run["run_id"])
            note = dict(**run, scope="direct", section="exchange", title="确认",
                        target_id=b["session_id"], request_id="once", body="版本是多少")
            result = await call("board_publish", **note)
            self.assertTrue((await call("board_publish", **note))["replayed"])
            [entry] = (await call("board_search", **run, query="版本"))["items"]
            self.assertEqual(entry["entry_id"], result["entry_id"])
            item = {**run, "entry_id": result["entry_id"]}
            self.assertEqual((await call("board_read", **item))["body"], note["body"])
            self.assertEqual(SessionClient(self.port, b["token"]).request("/board/read", item)["level"], 2)
            with self.assertRaises(SessionRequestError) as denied:
                SessionClient(self.port, c["token"]).request("/board/read", item)
            self.assertEqual(denied.exception.status, 403)
            blocked = await mcp.call_tool("board_publish", note | {"request_id": "other", "scope": "public"})
            self.assertTrue(blocked.is_error)
            context = await call("get_collaboration_context")
            self.assertEqual(context["session_id"], a["session_id"])
            receipt = await call("dispatch_task", revision=context["revision"], request_id="M1",
                                 tasks=[dict(target_id=c["session_id"], instruction="read only")])
            self.assertEqual(receipt["tasks"][0]["task_id"], host.claim(c["token"])["task_id"])
            host.board.operator(a["session_id"], 1, "options", **run, help=True, routing=True,
                                moderation=False, policy_revision=policy["policy_revision"])
            private=await call("board_publish",**run,scope="private",section="knowledge",
                               title="仓库容量",body="12",request_id="capacity")
            items=await call("board_retrieve",**run,query="仓库容量",scope="private")
            self.assertEqual(items["items"][0]["body"],"12")
            cached=await call("board_retrieve",**run,entry_id=private["entry_id"],known_version=1)
            self.assertTrue(cached["items"][0]["unchanged"])
            self.assertNotIn("body",cached["items"][0])
            declaration=await call("board_declare",**run,recent_work=["运力"])
            self.assertEqual(declaration["recent_work"],["运力"])
            post=host.board.agent(b["token"],"request-help",dict(**run,request_id="ask",tags=["载重"],
                title="当班容量",body="可用吨数",section="question"))
            await call("board_respond_help",**run,entry_id=post["entry_id"],request_id="respond",
                       action="answer",answer="20")
            result=await call("board_read",**run,entry_id=post["entry_id"])
            self.assertEqual(result["answer"],"20")
            self.assertIsNone(result["author"])
            q = await call("board_request_help", **run, section="question", request_id="Q1",
                           title="test", body="v?", tags=["python"])
            self.assertEqual((await call("board_read", **run, entry_id=q["entry_id"]))["level"],4)

    async def test_strict_desktop_scope_follows_thread_not_tool_arguments(self):
        class Desktop:
            def call(self, method, params):
                key = params["threadId"]
                return {"thread": {"id": key, "name": key, "cwd": str(PROJECT)}}

        sessions = self.harness.sessions
        panel = CodexPanel(sessions, PROJECT, self.port, rpc=Desktop())
        tree = panel.save_group({"root_thread": "A", "threads": ["A", "B", "C"], "template": "star",
                                 "desktop_root": True, "desktop_children": True})
        panel.enable(tree["root_id"], True)
        run = sessions.board.operator(tree["root_id"], tree["revision"], "open", admin_id=tree["root_id"])
        common = {"run_id": run["run_id"]}
        async with self.connect(harness="codex", desktop=True, legacy=True) as mcp:
            async def call(thread, tool, **args):
                result = await mcp.call_tool(tool, args, meta={"threadId": thread})
                self.assertFalse(result.is_error, result.content)
                return result.structured_content

            c = await call("C", "board_overview")
            application = await call("B", "board_request_room", **common, request_id="review",
                                     members=[c["session_id"]], purpose="确认版本")
            self.assertEqual(application["state"], "pending")
            self.assertEqual((await call("A", "board_overview"))["pending_rooms"], 1)
            room = application["room_id"]
            ready = await call("A", "wait_collaboration_events", seconds=1)
            self.assertEqual(ready["status"], "ready")
            self.assertIsNone((await call("C", "claim_task", expected=ready["expected"]))["task"])
            await call("A", "board_review_room", **common, room_id=room, action="approve")
            entry = await call("B", "board_publish", **common, scope="room", section="knowledge",
                               target_id=room, request_id="note", title="发布版", body="0.5")
            item = {**common, "entry_id": entry["entry_id"]}
            self.assertEqual((await call("C", "board_read", **item))["body"], "0.5")
            denied = await mcp.call_tool("board_read", item, meta={"threadId": "A"})
            self.assertTrue(denied.is_error)
            self.assertNotIn("0.5", str(denied.content))

    def test_service_selection(self):
        from desktop_router import choose, ToolError
        self.assertEqual(choose({"dev": (False,False)}, None), "dev")
        found = {"dev": (True,False), "release": (False,True)}
        with self.assertRaises(ToolError):
            choose(found, "release")
        with self.assertRaises(ToolError):
            choose({"dev":(False,False)}, "release")
        with self.assertRaises(ToolError):
            choose({"dev":(False,True), "release":(False,True)}, None)

    async def test_shared_router(self):
        import json
        from mcp.client import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        class Catalog:
            def call(self, method, params):
                key = params["threadId"]
                return {"thread": {"id": key, "name": key, "cwd": str(PROJECT)}}

        first = self.database
        services = {}
        for name in ("dev", "release", "dev2", "release2"):
            if name != "dev":
                self.start_host()
            panel = CodexPanel(self.harness.sessions, PROJECT, self.port, rpc=Catalog())
            tree = panel.save_group(dict(root_thread="A", threads=["A", "B"], template="star",
                                        desktop_root=True, desktop_children=True))
            panel.enable(tree["root_id"], True)
            services[name] = dict(port=self.port, database=str(self.database))
            if name == "dev2":
                host = self.harness.sessions
                with host._transaction() as (db,_):
                    tokens = dict(db.execute("SELECT thread_id,token FROM codex_tree_sessions"))
                run = host.board.operator(tree["root_id"],tree["revision"],"open")
                rid = run["run_id"]
                host.board.operator(tree["root_id"],tree["revision"],"options",rid,
                                    help=True,moderation=False,routing=False,policy_revision=run["policy_revision"])
                host.board.agent(tokens["B"],"subscribe",dict(run_id=rid,tags=["api"]))
                host.board.agent(tokens["A"],"request-help",dict(run_id=rid,tags=["api"],
                                 section="question",title="api",body="test",request_id="test-help"))
                expected=host.wait_events(tokens["B"],1)["expected"]
        cfg = first.parent / "router.json"
        cfg.write_text(json.dumps(services), encoding="utf8")
        params = StdioServerParameters(command=sys.executable, args=[str(PROJECT / "desktop_router.py")],
                                       env={"AGENTLINK_ROUTER": str(cfg)})
        async with stdio_client(params) as streams, ClientSession(*streams, read_timeout_seconds=10) as client:
            await client.initialize()

            async def call(name, thread="A", error=False, **args):
                reply = await client.call_tool(name, args, meta={"threadId":thread})
                self.assertEqual(bool(reply.is_error), error, str(reply.content)[:300])
                return reply.structured_content

            self.assertTrue((await call("load_collaboration_skill"))["selection_required"])
            await call("get_tree", error=True)
            await call("board_overview", tree_service="release", error=True)
            for service in services:
                result = await call("load_collaboration_skill", tree_service=service)
                self.assertEqual(result["skill"]["name"], "tree-session-collaboration")
                self.assertEqual("board_overview" in result["tools"], service.startswith("dev"))
            await call("board_overview",tree_service="release2",error=True)
            await call("board_overview",tree_service="dev2")
            self.assertTrue(expected["task_id"].startswith("board-"))
            await call("claim_task","B",expected=expected,tree_service="dev",error=True)
            wake=await call("claim_task","B",expected=expected)
            self.assertEqual(wake["tree_service"],"dev2")
            self.assertEqual(wake["task"]["notifications"][0]["kind"],"help")
            child = (await call("get_tree", tree_service="release"))["children"][0]
            job = await call("delegate", tree_service="release", child_id=child["child_id"], instruction="test")
            stage = dict(task_id=job["task_id"], attempt=1, stage=1)
            task = await call("claim_task", "B", expected=stage)
            self.assertEqual(task["tree_service"], "release")
            self.assertTrue(task["task"]["skill"]["body"])
            await call("get_tree", "B", tree_service="dev", error=True)
            await call("return_task", "B", task=stage, status="completed", content="done")
            self.assertEqual((await call("get_task_status", tree_service="release",
                                        task_id=job["task_id"]))["status"], "completed")

    async def test_desktop_identity_is_taken_from_mcp_metadata(self):
        class ThreadCatalog:
            def call(self, method, params):
                key = params["threadId"]
                return {"thread": {"id": key, "name": key, "cwd": str(PROJECT)}}

        panel = CodexPanel(self.harness.sessions, PROJECT, self.port, rpc=ThreadCatalog())
        request = {"root_thread": "A", "threads": ["A", "B"], "template": "star", "desktop_root": True}
        tree = panel.save_group(request | {"desktop_children": False})
        async with self.connect(harness="codex", desktop=True, legacy=True) as desktop:
            self.assertTrue((await desktop.call_tool("get_tree")).is_error)
            self.assertTrue((await desktop.call_tool("get_tree", meta={"threadId": "B"})).is_error)
            self.assertTrue((await desktop.call_tool("get_tree", {"threadId": "A"})).is_error)
            meta = {"threadId": "A"}
            result = await desktop.call_tool("get_tree", meta=meta)
            self.assertFalse(result.is_error, result.content)
            self.assertEqual(result.structured_content["session_id"], tree["root_id"])
            [route] = result.structured_content["children"]
            tree = panel.save_group(request | {"revision": tree["revision"], "desktop_children": True})
            panel.enable(tree["root_id"], True)
            task = await desktop.call_tool("delegate", {
                "child_id": route["child_id"], "binding_id": route["id"], "instruction": "answer from the child",
                "topology_revision": tree["revision"], "request_id": "desktop-root-test",
                "write_files": ["src/example.py"], "read_files": ["README.md"],
            }, meta=meta)
            self.assertFalse(task.is_error, task.content)
            task_id = task.structured_content["task_id"]
            task_stage = {"task_id": task_id, "attempt": 1, "stage": 1}
            root_claim = await desktop.call_tool("claim_task", {"expected": task_stage}, meta=meta)
            self.assertIsNone(root_claim.structured_content["task"])
            child_meta = {"threadId": "B"}
            claim = await desktop.call_tool("claim_task", {"expected": task_stage}, meta=child_meta)
            self.assertFalse(claim.is_error, claim.content)
            self.assertEqual(claim.structured_content["task"]["task_id"], task_id)
            self.assertEqual(claim.structured_content["task"]["write_files"], ["src/example.py"])
            self.assertEqual(claim.structured_content["task"]["read_files"], ["README.md"])
            panel.save_group(request | {"revision": tree["revision"], "threads": ["A"]})
            self.assertTrue((await desktop.call_tool("get_tree", meta=child_meta)).is_error)
            self.assertTrue((await desktop.call_tool("return_task", {"task": task_stage, "status": "completed",
                                   "content": "another chat"}, meta={"threadId": "C"})).is_error)
            returned = await desktop.call_tool("return_task", {"task": task_stage, "status": "completed",
                                    "content": "child result"}, meta=child_meta)
            self.assertFalse(returned.is_error, returned.content)
            status = await desktop.call_tool("get_task_status", {"task_id": task_id}, meta=meta)
            self.assertEqual(status.structured_content["result"], {"output": "child result"})

    async def test_graph_peers_over_desktop_stdio(self):
        class ThreadCatalog:
            def call(self, method, params):
                key = params["threadId"]
                return {"thread": {"id": key, "name": key}}

        panel = CodexPanel(self.harness.sessions, PROJECT, self.port, rpc=ThreadCatalog())
        group = panel.save_group({"topology": "graph", "threads": ["A", "B", "C"],
                                  "manager": "B", "template": "mesh"})
        self.assertTrue(group["enabled"])
        panel.enable(group["root_id"], False)  # Exercise explicit pause before the first claim.
        a, b, c = [member["session_id"] for member in group["members"]]
        async with self.connect(harness="codex", desktop=True, legacy=True) as desktop:
            async def call(thread, tool, args=None, *, denied=False):
                result = await desktop.call_tool(tool, args or {}, meta={"threadId": thread})
                self.assertEqual(result.is_error, denied, result.content)
                return result.structured_content

            await call("outside", "get_graph", denied=True)
            view = await call("C", "get_graph")
            self.assertEqual(view["session_id"], c)
            self.assertCountEqual([p["session_id"] for p in view["peers"]], [a, b])
            self.assertFalse(view["can_manage_graph"])
            self.assertTrue((await call("B", "get_graph"))["can_manage_graph"])
            self.assertEqual((await call("A", "get_tree"))["topology"], "graph")
            route = {"graph_id": view["graph_id"], "revision": view["revision"]}
            await call("A", "configure_graph", {**route, "template": "ring"}, denied=True)
            await call("C", "send_peer_message", {**route, "request_id": "msg", "text": "请查收", "peer_id": a})
            self.assertEqual((await call("B", "read_graph_messages"))["messages"], [])
            messages = await call("A", "read_graph_messages")
            self.assertEqual(messages["messages"][0]["text"], "请查收")
            self.assertEqual((await call("A", "read_graph_messages", {"after": messages["next_after"]}))["messages"], [])
            request = {**route, "request_id": "test", "tasks": [{"peer_id": a, "instruction": "核对"}]}
            receipt = await call("C", "request_collaboration", request)
            self.assertEqual(receipt, await call("C", "request_collaboration", request))
            task_id = receipt["tasks"][0]["task_id"]
            expected = {"task_id": task_id, "attempt": 1, "stage": 1}
            self.assertIsNone((await call("A", "claim_task", {"expected": expected}))["task"])
            panel.enable(group["root_id"], True)
            claim = await call("A", "claim_task", {"expected": expected})
            self.assertEqual(claim["task"]["topic_id"], receipt["topic_id"])
            self.assertEqual(claim["task"]["requester_id"], c)
            await call("A", "request_collaboration", {**route, "upstream": expected, "request_id": "cycle",
                       "tasks": [{"peer_id": c, "instruction": "loop"}]}, denied=True)
            await call("C", "broadcast_message", {**route, "request_id": "broadcast", "text": "新条件",
                                                   "topic_id": receipt["topic_id"]})
            updates = await call("A", "read_task_updates", {"task_id": task_id, "after": 0})
            self.assertEqual(updates["updates"][0]["content"]["text"], "新条件")
            await call("A", "return_task", {"task": expected, "status": "completed", "content": "已核对"})
            await call("B", "get_task_status", {"task_id": task_id}, denied=True)
            status = await call("C", "get_task_status", {"task_id": task_id, "acknowledge": True})
            self.assertEqual(status["result"]["output"], "已核对")

            mixed = panel.save_group({"group_id": a, "topology": "hybrid", "threads": ["A", "B", "C"],
                                      "manager": "B", "template": "custom", "revision": view["revision"],
                                      "links": [{"parent_id": "A", "child_id": "B"}],
                                      "edges": [{"source_id": "B", "target_id": "C"}]})
            view = await call("B", "get_graph")
            self.assertEqual(view["topology"], "hybrid")
            self.assertEqual(view["parent_id"], a)
            route = {"graph_id": mixed["graph_id"], "revision": mixed["revision"]}
            await call("B", "request_collaboration", {**request, **route, "request_id": "up"}, denied=True)
            await call("B", "send_peer_message", {**route, "peer_id": a, "request_id": "note", "text": "上行"})
            changed = await call("B", "configure_graph", {**route, "template": "custom", "edges": [],
                                 "links": [{"parent_id": a, "child_id": c}]})
            self.assertEqual(changed["links"][0]["child_id"], c)

    async def test_desktop_codex_result_retries_after_sender_disconnects(self):
        class ThreadCatalog:
            def call(self, method, params):
                return {"thread": {"id": params["threadId"], "name": params["threadId"]}}

        panel = CodexPanel(self.harness.sessions, PROJECT, self.port, rpc=ThreadCatalog())
        group = panel.save_group({"topology": "graph", "threads": list("ABCD"), "template": "mesh"})
        peers = [row["session_id"] for row in group["members"][1:]]
        async with self.connect(harness="codex", desktop=True, legacy=True) as desktop:
            async def call(thread, tool, **args):
                response = await desktop.call_tool(tool, args, meta={"threadId": thread})
                self.assertFalse(response.is_error, response.content)
                return response.structured_content

            batch = await call("A", "request_collaboration", graph_id=group["graph_id"], revision=group["revision"],
                               tasks=[{"peer_id": peer, "instruction": "check"} for peer in peers], request_id="burst")
            refs = []
            for label in "BCD":
                task = (await call(label, "claim_task"))["task"]
                refs.append({k: task[k] for k in ("task_id", "attempt", "stage")})
            for label, ref in zip("BCD", refs):
                receipt = await call(label, "return_task", task=ref, status="completed", content=label)
            self.assertEqual(receipt["status"], "buffered")
            self.assertTrue(receipt["auto_retry"])

        # The sender's stdio process is gone. A second process can free the slot by acknowledging.
        async with self.connect(harness="codex", desktop=True, legacy=True) as desktop:
            await call("A", "get_task_status", task_id=refs[0]["task_id"], acknowledge=True)
            status = await call("A", "get_batch_status", batch_id=batch["batch_id"])
            self.assertEqual(status["status"], "finished")
            self.assertEqual([item["result"]["output"] for item in status["tasks"]], list("BCD"))
            self.assertIsNone((await call("D", "claim_task"))["task"])

    async def test_plain_adapter_runs_configured_tree_over_stdio(self):
        async with self.connect(legacy=True) as mcp:
            discovered = await mcp.list_tools()
            self.assertCountEqual([tool.name for tool in discovered.tools], ["run_tree", "run_graph"])
            result = await mcp.call_tool("run_tree", {"question": "test the configured tree"})
            self.assertFalse(result.is_error, result.content)
            self.assertEqual(result.structured_content["answer"], "collaboration result")
            self.assertEqual(result.structured_content["status"], "completed")
            self.assertTrue((await mcp.call_tool("run_graph", {"question": "wrong mode"})).is_error)
            self.harness.communication_topology = "graph"
            result = await mcp.call_tool("run_graph", {"question": "test configured graph"})
            self.assertFalse(result.is_error, result.content)
            self.assertEqual(result.structured_content["answer"], "collaboration result")
            self.harness.mode = "single"
            denied = await mcp.call_tool("run_tree", {"question": "same question"})
            self.assertTrue(denied.is_error)

    async def test_codex_sessions_delegate_claim_and_return_over_stdio(self):
        registry = SessionClient(self.port)
        a = registry.request("", {"label": "Codex main"})
        b = registry.request("", {"label": "Existing worker"})
        parent = SessionClient(self.port, a["token"])
        parent.request("/bind", {"child_token": b["token"]})
        async with self.connect(a["token"], harness="codex") as mcp, self.connect(
            b["token"], harness="codex",
        ) as child:
            visible = {tool.name for tool in (await mcp.list_tools()).tools}
            self.assertTrue({"get_tree", "delegate", "delegate_many", "claim_task", "return_task",
                             "send_task_message", "read_task_updates", "wait_task_updates"} <= visible)
            self.assertTrue({"run_tree", "run_graph", "spawn_and_delegate"}.isdisjoint(visible))
            state = (await mcp.call_tool("get_tree")).structured_content
            [route] = state["children"]
            self.assertEqual(route["presence"]["status"], "online")
            self.assertIsNone((await child.call_tool("claim_task")).structured_content["task"])
            await child.call_tool("control_node", {"action": "suspend", "reason": "usage_limit_exceeded"})
            probe = await mcp.call_tool("request_recovery_probe", {"session_id": b["session_id"]})
            self.assertIsNotNone(probe.structured_content["presence"]["quota_probe"]["next_probe_at"])
            denied = await child.call_tool("request_recovery_probe", {"session_id": a["session_id"]})
            self.assertTrue(denied.is_error)
            await child.call_tool("control_node", {"action": "resume"})
            task = await mcp.call_tool("delegate", {
                "child_id": b["session_id"], "binding_id": route["id"], "instruction": "existing only",
            })
            self.assertFalse(task.is_error, task.content)
            claimed = (await child.call_tool("claim_task")).structured_content["task"]
            self.assertEqual(claimed["task_id"], task.structured_content["task_id"])
            self.assertEqual(claimed["instruction"], "existing only")
            task_ref = {"task_id": claimed["task_id"]}
            paused = await mcp.call_tool("control_task", {**task_ref, "action": "suspend", "reason": "test"})
            self.assertEqual(paused.structured_content["status"], "suspended")
            self.assertTrue((await child.call_tool("control_task", {**task_ref, "action": "takeover"})).is_error)
            await mcp.call_tool("control_task", {**task_ref, "action": "resume"})
            claimed = (await child.call_tool("claim_task")).structured_content["task"]
            self.assertEqual(claimed["stage"], 2)
            self.assertGreater(claimed["stage_remaining_seconds"], 0)
            stage = {key: claimed[key] for key in ("task_id", "attempt", "stage")}
            sent = await mcp.call_tool("send_task_message", {
                "task_id": stage["task_id"], "kind": "note", "text": "new context",
            })
            self.assertEqual(sent.structured_content["status"], "queued")
            updates = (await child.call_tool("wait_task_updates", {"upstream": stage})).structured_content
            self.assertEqual(updates["status"], "updates_available")
            self.assertEqual(updates["updates"][0]["content"]["text"], "new context")
            result = {"task": stage,
                      "status": "completed", "content": "returned by the existing session"}
            self.assertTrue((await mcp.call_tool("return_task", result)).is_error)
            self.assertFalse((await child.call_tool("return_task", result)).is_error)
            output = await mcp.call_tool("get_task_status", {"task_id": claimed["task_id"], "acknowledge": True})
            self.assertEqual(output.structured_content["result"], {"output": result["content"]})

    async def test_root_tools_and_result_acknowledgement_over_stdio(self):
        register = SessionClient(self.port)
        credentials = {label: register.request("", {"label": label}) for label in "ABC"}
        clients = {name: SessionClient(self.port, auth["token"]) for name, auth in credentials.items()}
        ids = {name: auth["session_id"] for name, auth in credentials.items()}
        clients["A"].request("/tree/create", {
            "member_tokens": [credentials[name]["token"] for name in "BC"],
        })
        async with (
            self.connect(credentials["A"]["token"]) as root,
            self.connect(credentials["B"]["token"]) as child,
            self.connect(credentials["C"]["token"]) as peer,
        ):
            root_tools = {tool.name for tool in (await root.list_tools()).tools}
            child_tools = {tool.name for tool in (await child.list_tools()).tools}
            self.assertEqual(root_tools - child_tools, {"configure_tree", "move_tree_node"})
            tree = (await root.call_tool("get_tree")).structured_content["tree"]
            self.assertEqual(clients["A"].request("/tree"), tree)
            changed = await root.call_tool("configure_tree", {
                "template": "chain", "order": [ids[name] for name in "ABC"], "revision": tree["revision"],
            })
            self.assertFalse(changed.is_error, changed.content)
            self.assertEqual(changed.structured_content["links"][-1],
                             {"parent_id": ids["B"], "child_id": ids["C"]})
            moved = await root.call_tool("move_tree_node", {
                "child_id": ids["C"], "parent_id": ids["A"], "revision": changed.structured_content["revision"],
            })
            self.assertFalse(moved.is_error, moved.content)
            stale = await root.call_tool("move_tree_node", {
                "child_id": ids["C"], "parent_id": ids["B"], "revision": tree["revision"],
            })
            self.assertTrue(stale.is_error)
            batch_request = {
                "tasks": [{"child_id": ids[name], "instruction": f"check {name}"} for name in "BC"],
                "topology_revision": moved.structured_content["revision"],
                "request_id": "mcp-batch-1",
            }
            grouped = await root.call_tool("delegate_many", batch_request)
            self.assertFalse(grouped.is_error, grouped.content)
            replay = await root.call_tool("delegate_many", batch_request)
            self.assertEqual(replay.structured_content, grouped.structured_content)
            conflict = await root.call_tool("delegate_many", {**batch_request, "tasks": batch_request["tasks"][::-1]})
            self.assertTrue(conflict.is_error)
            batch_id = grouped.structured_content["batch_id"]
            task_ids = {name: task["task_id"] for name, task in zip("BC", grouped.structured_content["tasks"])}
            early = await root.call_tool("get_batch_status", {"batch_id": batch_id})
            self.assertEqual(early.structured_content["status"], "pending")
            private = await child.call_tool("get_batch_status", {"batch_id": batch_id})
            self.assertTrue(private.is_error)
            for name in "BC":
                claimed = clients[name].request("/claim", {})["task"]
                self.assertEqual(claimed["task_id"], task_ids[name])
                clients[name].request("/result", {
                    "task_id": task_ids[name], "attempt": claimed["attempt"], "stage": claimed["stage"],
                    "status": "completed", "content": f"{name} reported",
                })
            self.assertEqual(clients["A"].request("/flow", {})["signal"], "busy")
            denied = await child.call_tool("get_task_status", {"task_id": task_ids["C"]})
            self.assertTrue(denied.is_error)
            read = await root.call_tool("get_task_status", {"task_id": task_ids["C"]})
            self.assertEqual(read.structured_content["result"], {"output": "C reported"})
            self.assertEqual(clients["A"].request("/flow", {})["unread"], 2)
            for _ in range(2):
                confirmed = await root.call_tool("get_task_status", {
                    "task_id": task_ids["C"], "acknowledge": True,
                })
                self.assertEqual(confirmed.structured_content["result"], {"output": "C reported"})
                self.assertEqual(clients["A"].request("/flow", {})["unread"], 1)
            with self.assertRaises(SessionRequestError) as unauthorized:
                clients["B"].request("/task-status", {"task_id": task_ids["B"], "acknowledge": True})
            self.assertEqual(unauthorized.exception.status, 403)
            finished = await root.call_tool("get_batch_status", {"batch_id": batch_id, "acknowledge": True})
            self.assertEqual(finished.structured_content["status"], "finished")
            self.assertEqual([task["result"]["output"] for task in finished.structured_content["tasks"]],
                             ["B reported", "C reported"])
            self.assertEqual(clients["A"].request("/flow", {})["unread"], 0)

            queued = await root.call_tool("delegate", {"child_id": ids["B"], "instruction": "check one year"})
            task_id = queued.structured_content["task_id"]
            claimed = clients["B"].request("/claim", {})["task"]
            clients["B"].request("/result", {
                "task_id": task_id, "attempt": claimed["attempt"], "stage": claimed["stage"],
                "status": "needs_clarification", "content": "Which year?",
            })
            clarification = await root.call_tool("get_task_status", {"task_id": task_id, "acknowledge": True})
            self.assertEqual(clarification.structured_content["result"], {"question": "Which year?"})
            queued_again = await root.call_tool("provide_clarification", {"task_id": task_id, "context": "2026"})
            self.assertEqual(queued_again.structured_content["status"], "queued")
            retried = clients["B"].request("/claim", {})["task"]
            self.assertEqual((retried["attempt"], retried["clarification"]), (2, "2026"))
            change = await root.call_tool("move_tree_node", {
                "child_id": ids["C"], "parent_id": ids["B"], "revision": moved.structured_content["revision"],
            })
            self.assertFalse(change.is_error, change.content)
            outer = {key: retried[key] for key in ("task_id", "attempt", "stage")}
            nested = await child.call_tool("delegate", {"child_id": ids["C"], "instruction": "check 2026",
                                                       "upstream": outer})
            self.assertFalse(nested.is_error, nested.content)
            leaf = (await peer.call_tool("claim_task")).structured_content["task"]
            self.assertEqual(leaf["overall_deadline_at"], retried["overall_deadline_at"])
            leaf_stage = {key: leaf[key] for key in ("task_id", "attempt", "stage")}
            result = await peer.call_tool("return_task", {
                "task": leaf_stage, "status": "completed", "content": "checked 2026",
            })
            self.assertFalse(result.is_error, result.content)
            resumed = (await child.call_tool("claim_task")).structured_content["task"]
            self.assertEqual(resumed["stage"], outer["stage"] + 1)
            self.assertEqual(resumed["subtask_results"][0]["content"], {"output": "checked 2026"})
