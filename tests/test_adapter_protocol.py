"""Black-box ALAP conformance tests with an unknown adapter and real HTTP/SQLite."""
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class AdapterTest(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.env = dict(os.environ, AGENTLINK_HOME=home, AGENT_DB_PATH="test.db",
                        AGENT_MODEL_BACKEND="demo", PYTHONUTF8="1",
                        AGENTLINK_ADAPTER_HOME=str(Path(home)/"state"))
        self.start()
        self.addCleanup(self.stop)
        self.child = self.post("/sessions", "", {"label": "试验节点"})
        self.token = self.child["token"]
        self.manifest = dict(id="lab-editor", name="Lab Editor", version="1.2.3", transport="http",
                             protocol_versions=["2.0", "1.0"], skill_mode="dynamic",
                             capabilities={"skill_loading": True, "session_wakeup": True})
        self.body = dict(manifest=self.manifest, instance_id="profile1", generation=0,
                         session=dict(native_session_id="native-01", title="中文会话"))

    def start(self):
        from agent_harness.core import Harness, Store
        from agent_harness.server import HarnessHTTPServer
        from threading import Thread
        from types import SimpleNamespace
        self.harness = Harness(Store(Path(self.env["AGENTLINK_HOME"]) / "test.db"), SimpleNamespace(backend="demo", answer=lambda *_: "demo"))
        self.server = HarnessHTTPServer(("127.0.0.1", 0), self.harness)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.harness.close()

    def post(self, path, token, body, error=None):
        req = Request(self.base + path, json.dumps(body).encode(), {
            "Content-Type": "application/json", "Authorization": "Bearer " + token})
        try:
            with urlopen(req, timeout=5) as res:
                result = json.load(res)
        except HTTPError as exc:
            self.assertEqual(exc.code, error, exc.read() if exc.code != error else path)
            return json.load(exc)
        self.assertIsNone(error)
        return result

    def call(self, op, body=None, error=None):
        return self.post("/adapters/v1/" + op, self.token, body or {}, error)

    def event(self, seq, kind, error=None):
        return self.call("event", dict(connection_id=self.connection, sequence=seq, type=kind), error)

    def check_notification(self, strict):
        self.connection = self.call("connect", self.body)["connection_id"]
        self.event(1, "session.ready")
        host = self.harness.sessions
        parent = host.register("parent")
        target = self.child["session_id"]
        if strict:
            group = host.create_tree(parent["token"], [self.token], "star")
            run = host.board.operator(parent["session_id"], group["revision"], "open")
            host.board.agent(parent["token"], "publish", dict(
                run_id=run["run_id"], request_id="ask", scope="direct", section="exchange",
                title="ask", body="hidden-question", target_id=target, requires_reply=True))
        else:
            group = host.create_graph(parent["token"], [self.token], manager_id=parent["session_id"])
            host.graph.send(parent["token"], group["graph_id"], 1, "ask", "hidden-question", peer_id=target)
        caps = self.call("capabilities")
        self.assertEqual(caps["strict_active"], strict)
        kind = "board_wake" if strict else "message_wake"
        self.assertTrue(caps["features"][kind])
        self.assertIsNone(self.call("pending")["event"])
        opts = {"notifications": True}
        self.event(2, "session.busy")
        self.assertIsNone(self.call("pending", opts)["event"])
        self.event(3, "session.ready")
        event = self.call("pending", opts)["event"]
        self.assertEqual(event["type"], "notification.available")
        self.assertNotIn("hidden-question", str(event))
        claim = dict(expected=event["expected"], connection_id=self.connection, include_skill=True)
        self.assertEqual(self.post("/sessions/claim", self.token, claim)["task"]["kind"], kind)
        self.assertIsNone(self.post("/sessions/claim", self.token, claim)["task"])

    def test_board_wake(self):
        self.check_notification(True)

    def test_message_wake(self):
        self.check_notification(False)

    def test_discovery_select(self):
        def panel(body=None):
            req = Request(self.base + "/tree-panel/api/adapters", json.dumps(body).encode() if body else None,
                {"Content-Type":"application/json","Origin":self.base,"X-AgentLink-Panel":"1"})
            with urlopen(req, timeout=5) as response:
                return json.load(response)
        self.manifest["capabilities"]["session_discovery"] = True
        key = "a"*48
        page = dict(adapter_id=self.manifest["id"],instance_id="profile1",sessions=[self.body["session"].copy()])
        path = "/adapters/v1/catalog"
        self.post(path, key, page, 403)
        panel(dict(action="import",manifest=self.manifest))
        self.post(path, key, page | {"more": True})
        self.assertFalse(panel()["instances"][0]["online"])
        self.post(path, key, page | {"offset":1, "sessions":[]})
        self.post(path, "b"*48, page, 403)
        self.assertFalse(panel()["instances"][0]["sessions"][0]["selected"])
        self.assertFalse(panel()["connections"])
        self.body.update(discovery_key=key)
        self.call("connect", self.body, 403)
        change = dict(action="select",id=self.manifest["id"],instance_id="profile1",
                      native_session_id="native-01",selected=True)
        panel(change)
        self.stop()
        self.start()
        self.assertEqual(self.post(path,key,page)["selected"], ["native-01"])
        self.body["session"]["discoverable"] = True
        self.call("connect", self.body)
        self.assertEqual(len(panel()["connections"]),1)
        self.assertNotIn(key,json.dumps(panel()))
        panel(change | {"selected":False})
        self.assertFalse(panel()["connections"])
        self.assertFalse(self.post(path,key,page)["selected"])
        self.call("connect",self.body | {"generation":1},403)

    def test_validation(self):
        for field, value, status, code in [
                ("protocol_versions", ["2.0"], 422, "unsupported_version"),
                ("capabilities", {"skill_loading": "false"}, 400, "invalid_request"),
                ("capabilities", {"grant_admin": True}, 400, "invalid_request"),
                ("capabilities", {"native_queue": True}, 422, "invalid_capabilities"),
                ("entrypoint", "arbitrary", 400, "invalid_request")]:
            body = self.body | {"manifest": self.manifest | {field: value}}
            self.assertEqual(self.call("connect", body, status)["code"], code)
        self.assertEqual(self.post("/adapters/v1/connect", "invalid", self.body, 403)["code"], "access_denied")
        self.assertEqual(self.call("status", error=409)["code"], "not_connected")
        self.assertEqual(self.call("connect", self.body)["protocol_version"], "1.0")

    def test_identity(self):
        self.call("connect", self.body)
        other = self.post("/sessions", "", {"label": "另一节点"})["token"]
        self.assertEqual(self.post("/adapters/v1/connect", other, self.body, 409)["code"], "identity_conflict")
        self.post("/adapters/v1/connect", other, self.body | {"instance_id": "profile2"})
        self.post("/sessions/presence", self.token, dict(lease="fake", active=True), 409)
        self.post("/sessions/runtime", self.token, dict(backend="codex"), 409)
        self.post("/sessions/pending", self.token, dict(native_session_id="other"), 403)

    def test_restart_and_fencing(self):
        self.connection = self.call("connect", self.body)["connection_id"]
        self.event(1, "session.ready")
        self.stop()
        self.start()
        self.assertEqual(self.call("status")["state"], "offline")
        self.assertEqual(self.event(2, "heartbeat", 409)["code"], "lease_expired")
        self.assertEqual(self.call("connect", self.body, 409)["code"], "stale_generation")
        self.body["generation"] = 1
        self.call("connect", self.body)
        self.assertEqual(self.event(2, "session.ready", 409)["code"], "stale_connection")
        self.post("/sessions/claim", self.token, dict(connection_id=self.connection), 409)

    def test_duplicate_and_gap(self):
        self.connection = self.call("connect", self.body)["connection_id"]
        self.assertEqual(self.event(1, "session.busy")["state"], "busy")
        self.assertEqual(self.event(1, "session.busy")["sequence"], 1)
        self.assertEqual(self.event(1, "session.ready", 409)["code"], "sequence_conflict")
        self.event(3, "heartbeat", 409)
        self.assertEqual(self.event(2, "heartbeat")["state"], "busy")
        self.assertEqual(self.event(3, "session.error")["state"], "error")
        self.assertEqual(self.event(4, "session.offline")["state"], "offline")
        self.event(5, "session.ready", 409)

    def test_legacy_parent_delivery(self):
        root = self.post("/sessions", "", {"label": "legacy"})["token"]
        self.connection = self.call("connect", self.body)["connection_id"]
        self.post("/sessions/bind", root, dict(child_token=self.token))
        self.event(1, "session.busy")
        task = self.post("/sessions/delegate", root, dict(child_id=self.child["session_id"],
                         instruction="只回复中文确认", workspace_access="read"))
        self.assertIsNone(self.call("pending")["event"])
        expected = dict(task_id=task["task_id"], attempt=1, stage=1)
        self.post("/sessions/claim", self.token, dict(expected=expected), 409)
        self.assertIsNone(self.post("/sessions/claim", self.token,
                                    dict(expected=expected, connection_id=self.connection))["task"])
        self.event(2, "session.ready")
        event = self.call("pending")["event"]
        self.assertEqual(event["type"], "task.available")
        self.assertEqual(event, self.call("pending")["event"])
        self.assertNotIn("instruction", event)
        ref = event["expected"]
        self.assertEqual(ref["task_id"], task["task_id"])
        def claim(_):
            return self.post("/sessions/claim", self.token, dict(expected=ref, include_skill=True, connection_id=self.connection))["task"]
        with ThreadPoolExecutor(2) as pool:
            claimed = [t for t in pool.map(claim, range(2)) if t]
        self.assertEqual(len(claimed), 1)
        self.assertIn("只回复中文确认", json.dumps(claimed, ensure_ascii=False))
        result = ref | dict(status="completed", content="已确认")
        self.post("/sessions/result", root, result, 403)
        self.post("/sessions/result", self.token, result)
        self.post("/sessions/result", self.token, result)
        final = self.post("/sessions/task-status", root, dict(task_id=ref["task_id"], acknowledge=True))
        self.assertEqual(final["result"]["output"], "已确认")
        self.assertIsNone(self.call("pending")["event"])

    def test_panel_kit_and_registration(self):
        from io import BytesIO
        from zipfile import ZipFile
        origin = self.base
        def panel(body=None):
            origin = self.base
            endpoint = origin + "/tree-panel/api/adapters"
            request = Request(endpoint, json.dumps(body).encode() if body else None,
                              {"Content-Type": "application/json", "Origin": origin, "X-AgentLink-Panel": "1"})
            with urlopen(request, timeout=5) as response:
                return json.load(response)

        with urlopen(origin + "/tree-panel/adapter-kit.zip", timeout=5) as response:
            with ZipFile(BytesIO(response.read())) as kit:
                self.assertIsNone(kit.testzip())
                for name in kit.namelist():
                    self.assertNotIn(self.token.encode(), kit.read(name))
                self.assertEqual([n for n in kit.namelist() if n.endswith("/adapter.json")], [])
                self.assertIn("AgentLink-Adapter-Kit/alap-v1/adapter.example.json", kit.namelist())
                self.assertEqual(sum(n.endswith("/SKILL.md") for n in kit.namelist()), 3)
                self.assertIn("AgentLink-Adapter-Kit/START-HERE.md", kit.namelist())
        self.post("/tree-panel/api/adapters", "", dict(action="import", manifest=self.manifest), 403)
        with self.assertRaises(HTTPError) as bad:
            panel(dict(action="import", manifest=self.manifest | {"entrypoint": "ignore"}))
        self.assertEqual(bad.exception.code, 400)
        panel(dict(action="import", manifest=self.manifest))
        self.call("connect", self.body)
        self.assertEqual(panel()["connections"], [])
        self.stop()
        self.start()
        self.assertEqual(panel()["manifests"], [self.manifest])
        self.body["session"]["discoverable"] = True
        self.connection = self.call("connect", self.body | {"generation": 1})["connection_id"]
        self.event(1, "session.busy")
        view = panel()
        self.assertEqual(view["connections"][0]["state"], "busy")
        self.assertNotIn(self.token, json.dumps(view))
        self.assertNotIn(self.connection, json.dumps(view))
        panel(dict(action="forget", id=self.manifest["id"]))
        self.assertEqual(panel()["manifests"], [])
        self.assertEqual(len(panel()["connections"]), 1)
