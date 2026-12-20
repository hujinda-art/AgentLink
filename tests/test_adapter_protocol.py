"""Black-box ALAP conformance tests with an unknown adapter and real HTTP/SQLite."""
import json
import os
import subprocess
import sys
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
                        MINIMAX_HOME=str(Path(home)/".minimax"),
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
        self.proc = subprocess.Popen([sys.executable, "-m", "agentlink", "serve", "--port", "0"],
                                     env=self.env, stdout=subprocess.PIPE, text=True, encoding="utf8")
        self.base = self.proc.stdout.readline().split()[4]

    def stop(self):
        profile = Path(self.env["AGENTLINK_HOME"])
        instance = json.loads((profile / "runtime.json").read_bytes())["instance"]
        (profile / ("stop-" + instance)).touch()
        self.proc.wait(timeout=10)
        self.proc.stdout.close()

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

    def test_mcode_managed(self):
        import sqlite3
        import time
        from agentlink.mcode.alap_core import manifest_for
        root = Path(self.env["MINIMAX_HOME"])
        def panel(body=None, path="adapters"):
            req = Request(self.base+"/tree-panel/api/"+path, json.dumps(body).encode() if body else None,
                {"Content-Type":"application/json","Origin":self.base,"X-AgentLink-Panel":"1"})
            try:
                with urlopen(req, timeout=5) as res:
                    return json.load(res)
            except HTTPError as exc:
                if root.exists():
                    self.fail(exc.read().decode())
                raise
        def wait(check):
            for _ in range(60):
                if check(panel()):
                    return
                time.sleep(.15)
            self.fail("MiniMax timeout")
        register = dict(action="import",manifest=manifest_for({}))
        with self.assertRaises(HTTPError):
            panel(register)
        self.assertFalse(root.exists())
        path = root/"v2/sqlite/runtime-state.sqlite"
        path.parent.mkdir(parents=True)
        db=sqlite3.connect(path)
        db.execute("create table local_runtime_sessions(session_id,title,workspace_dir,updated_at_ms,visibility,archived,session_kind)")
        db.executemany("insert into local_runtime_sessions values(?,?,?,?,?,?,?)",
            [(f"demo-{i}",f"对话{i}","work",i,"hidden" if i==0 else "visible",int(i==1),"conversation") for i in range(104)])
        db.commit()
        db.close()
        (root/"mcp.json").write_text('{"mcpServers":{"keep":{}}}')
        (root/"hooks.json").write_text('{"hooks":{"Stop":[{"hooks":[{"name":"keep"}]}]}}')
        self.assertTrue(panel(register)["managed"])
        self.assertTrue(panel(register)["managed"])
        self.assertEqual(len(list((root/"skills").glob("*/SKILL.md"))),3)
        self.assertEqual(len(json.loads((root/"hooks.json").read_bytes())["hooks"]["Stop"]),2)
        servers = json.loads((root/"mcp.json").read_bytes())["mcpServers"]
        self.assertIn("keep",servers)
        self.assertEqual(servers["agentlink-alap"]["args"][-1],"agentlink.mcode.alap_mcp_server")
        wait(lambda x:x["instances"] and x["instances"][0]["online"])
        self.assertEqual(len(panel()["instances"][0]["sessions"]),102)
        self.assertFalse(panel()["connections"])
        select = dict(action="select",id="mcode",instance_id="mcode-local-history",native_session_id="demo-2",selected=True)
        panel(select)
        wait(lambda x:x["connections"] and x["connections"][0]["state"]=="idle")
        ext = panel(path="external-sessions")["sessions"]
        self.assertEqual(ext[0]["instance_id"],select["instance_id"])
        self.assertEqual(ext[0]["adapter_name"], "MiniMax Code")
        self.assertTrue(ext[0]["catalog_selected"])
        self.stop()
        self.start()
        wait(lambda x:x["connections"][0]["state"]=="idle")
        self.assertEqual(panel(path="external-sessions")["sessions"][0]["session_id"],ext[0]["session_id"])
        panel(select | dict(selected=False))
        self.assertFalse(panel(path="external-sessions")["sessions"])
        panel(dict(action="forget",id="mcode"))
        self.assertFalse(panel()["instances"])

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
                from agentlink.mcode.alap_core import manifest_for
                self.assertEqual(json.loads(kit.read("AgentLink-Adapter-Kit/alap-v1/mcode/adapter.json")), manifest_for({}))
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
