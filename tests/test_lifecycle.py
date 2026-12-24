"""Black-box tests against the installed distribution, never the user's host."""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from contextlib import closing
from pathlib import Path


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())) / "独立 profile"
        self.env = dict(os.environ, PYTHONUTF8="1", AGENTLINK_HOME=str(self.home),
                        AGENTLINK_PORT="0", AGENT_MODEL_BACKEND="demo", AGENT_DB_PATH="data/harness.db")
        self.env.update(CODEX_HOME=str(self.home / ".codex"), DSH_HOME=str(self.home / ".dsh"),
                        XDG_CONFIG_HOME=str(self.home / ".config"))
        self.db = self.home / "data/harness.db"
        self.addCleanup(self.cli, "stop")

    def cli(self, *args, module="agentlink", success=True):
        result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-m", module, *args],
                                env=self.env, capture_output=True, encoding="utf-8", timeout=35)
        self.assertEqual(result.returncode == 0, success, (result.stdout, result.stderr))
        return result.stdout

    def state(self):
        return json.loads((self.home / "runtime.json").read_text(encoding="utf-8"))

    def register(self):
        return json.loads(self.cli("register", "demo", module="agentlink.sessions"))

    def test_independent_panel_instances(self):
        import time
        self.cli("start")
        parent = self.state()
        child = self.home / "data/instances/release2"
        env = dict(self.env, AGENTLINK_FLEET=str(self.home), AGENTLINK_HOME=str(child))
        self.addCleanup(subprocess.run, [sys.executable, "-I", "-m", "agentlink", "stop"],
                        env=env, capture_output=True, timeout=35)

        def call(port, **body):
            origin = f"http://127.0.0.1:{port}"
            req = Request(origin + "/tree-panel/api/instances",
                          json.dumps(body).encode() if body else None,
                          {"Origin": origin, "X-Tree-Panel": "instances", "Content-Type": "application/json"})
            with urlopen(req, timeout=30) as resp:
                return json.load(resp)

        port = call(parent["port"], action="create", name="release2")["port"]
        self.assertNotEqual(port, parent["port"])
        self.assertTrue((child / "data/harness.db").is_file())
        info = call(port)
        self.assertEqual(info["current"], "release2")
        self.assertEqual([i["status"] for i in info["instances"]], ["online", "current"])
        control = dict(name="release2", generation=info["control"]["generation"])
        with self.assertRaises(HTTPError) as exc:
            call(port, action="force", **control)
        self.assertEqual(exc.exception.code, 409)
        call(port, action="stop", **control)
        for _ in range(100):
            if not (child / "runtime.json").exists():
                break
            time.sleep(.1)
        self.assertEqual(call(parent["port"])["instances"][1]["status"], "offline")
        self.assertEqual(call(parent["port"], action="start", name="release2")["port"], port)
        self.assertNotEqual(call(port)["control"]["generation"], control["generation"])
        self.assertEqual(parent, self.state())

    def test_panel_installation(self):
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home))
        self.cli("start")
        origin = "http://127.0.0.1:" + str(self.state()["port"])
        endpoint = origin + "/tree-panel/api/harness"

        def call(body=None, source=origin):
            payload = json.dumps(body).encode() if body is not None else None
            headers = {"Origin": source, "X-AgentLink-Panel": "1", "Content-Type": "application/json"}
            with urlopen(Request(endpoint, payload, headers), timeout=5) as result:
                return json.load(result)

        def change(action):
            request = {"action": action, "clients": ["dsh", "opencode"], "replace": False}
            plan = call(request)
            self.assertTrue(plan["changes"])
            self.assertTrue(call(dict(request, confirmation=plan["confirmation"]))["applied"])

        self.assertTrue(call()["first_run"])
        self.assertTrue(call({"action": "finish_setup"})["finished"])
        self.assertFalse(call()["first_run"])
        rows = call()["clients"]
        self.assertTrue(all(not row["adapter_recent"] and not row["online"] for row in rows))
        signal = self.home / "data/tree-node-dsh/.adapter-active"
        signal.parent.mkdir(parents=True, exist_ok=True)
        signal.touch()
        self.assertTrue(call()["clients"][1]["adapter_recent"])
        os.utime(signal, (1, 1))
        self.assertFalse(call()["clients"][1]["adapter_recent"])
        self.assertTrue(all(Path(row["config"]).is_relative_to(self.home) for row in rows))
        self.assertEqual(len(rows), 3)
        cfg = self.home / ".dsh/profiles/desktop/cordis.patch.yml"
        options = {"clients": ["dsh"], "action": "install", "replace": False}
        with self.assertRaises(HTTPError) as forbidden:
            call(options, "http://localhost:1")
        self.assertEqual(forbidden.exception.code, 403)
        for invalid in ({"clients": ["invalid"]}, {"clients": []}, {"replace": "false"},
                        {"user_home": "elsewhere"}, {"confirmation": {}}):
            with self.assertRaises(HTTPError) as bad:
                call(options | invalid)
            self.assertEqual(bad.exception.code, 400)
        preview = call(options)
        self.assertFalse(cfg.exists())
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("# keep my change\n")
        with self.assertRaises(HTTPError):
            call(options | {"confirmation": preview["confirmation"]})
        self.assertEqual(cfg.read_text(), "# keep my change\n")
        for action, status in (("install", "ready"), ("disable", "disabled"), ("install", "ready")):
            change(action)
            self.assertEqual([row["status"] for row in call()["clients"][1:]], [status, status])
        change("uninstall")
        self.assertEqual(cfg.read_text(), "# keep my change\n")
        self.assertFalse((self.home / ".codex/config.toml").exists())

    def test_lifecycle(self):
        self.cli("init")
        env = self.home / ".env"
        env.write_text("# preserved\n", encoding="utf-8")
        self.cli("init")
        self.assertEqual(env.read_text(), "# preserved\n")
        self.cli("status", success=False)
        self.cli("start")
        before = self.state()
        self.assertIn(str(before["pid"]), self.cli("start"))
        self.cli("serve", "--port", "0", success=False)
        self.assertEqual(before, self.state())
        original = self.env
        self.env = dict(original, AGENTLINK_HOME=str(self.home / "other"), AGENT_DB_PATH=str(self.db))
        try:
            self.cli("serve", "--port", "0", success=False)
        finally:
            self.env = original
        first = self.register()
        self.assertIn("SQLite v1", self.cli("doctor"))
        self.cli("restart", "--port", "0")
        self.assertNotEqual(before["instance"], self.state()["instance"])
        self.assertEqual(first, self.register())
        self.cli("stop")
        self.assertFalse((self.home / "runtime.json").exists())
        self.assertFalse(list(self.home.glob("stop-*")))
        self.assertNotIn("Traceback", (self.home / "logs/agentlink.log").read_text(encoding="utf-8"))

    def test_collision_and_invalid_record(self):
        self.cli("init")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            port = sock.getsockname()[1]
            self.env["AGENTLINK_PORT"] = str(port)
            (self.home / "runtime.json").write_text("{}", encoding="utf-8")
            self.cli("stop")
            self.cli("start", "--port", str(port), success=False)
            self.cli("start")
            self.assertNotEqual(self.state()["port"], port)
            self.cli("stop")
            self.assertEqual(sock.getsockname()[1], port)

    def test_migration_and_future_version(self):
        self.cli("start")
        identity = self.register()
        old = self.state()["port"]
        self.cli("stop")
        root = self.home / "data/agent-sessions"
        (root / str(old)).mkdir()
        next(root.glob("db-*/demo.json")).rename(root / str(old) / "demo.json")
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA user_version=0")
        self.cli("start")
        self.assertEqual(identity, self.register())
        self.cli("stop")
        backups = list(self.db.parent.glob("*.bak"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as backup:
            self.assertEqual(backup.execute("PRAGMA user_version").fetchone()[0], 0)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            db.execute("PRAGMA user_version=999")
        self.cli("start", success=False)
        self.cli("doctor", success=False)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 999)
