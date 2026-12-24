import sqlite3
from contextlib import closing
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agentlink.host import instances
from agentlink.mcp import ToolError, _desktop_session


class DevelopmentLinkTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(instances, "LINK", self.base/"link.txt"))
        self.enterContext(patch.object(instances, "FLEET", self.base))
        self.enterContext(patch.object(instances, "MANIFEST", self.base/"instances.json"))
        self.enterContext(patch.object(instances, "NAME", "release"))
        self.handler = SimpleNamespace(
            server=SimpleNamespace(server_port=18765),
            headers={"Host": "127.0.0.1:18765", "Origin": "http://127.0.0.1:18765", "X-Tree-Panel": "instances"},
            lifecycle=SimpleNamespace(status=lambda: {}),
        )

    def test_missing_or_moved_checkout(self):
        self.assertIn("link-dev", instances.inventory(self.handler)["dev_error"])
        with self.assertRaises(ValueError):
            instances.link_dev(self.base)
        self.assertFalse(instances.LINK.exists())
        instances.LINK.write_text(str(self.base), encoding="utf8")
        with self.assertRaises(ValueError):
            instances.operate(self.handler, {"action": "create", "name": "dev3"})
        self.assertFalse(instances.MANIFEST.exists())
        instances.link_dev(None)
        self.assertFalse(instances.LINK.exists())

    def test_create_uses_local_configuration_only(self):
        extra = dict(name="release2", port=18766, status="offline", release=True)
        with patch.object(instances, "development", return_value={"instances": [extra]}) as bridge:
            instances.link_dev(self.base)
            self.assertIn(extra, instances.inventory(self.handler)["instances"])
            with self.assertRaises(ValueError):
                instances.operate(self.handler, dict(name="release2", action="create"))
            bridge.reset_mock()
            for body in (dict(name="dev3", action="create", root="other"),
                         dict(name="dev/../bad", action="create")):
                with self.assertRaises(ValueError):
                    instances.operate(self.handler, body)
            bridge.assert_not_called()
            bridge.return_value = dict(name="dev3", port=21003)
            self.assertEqual(instances.operate(self.handler, dict(name="dev3", action="create"))[0], 200)
            bridge.assert_called_once_with(self.base.resolve(), "create", "dev3")


class DesktopRoutingTest(unittest.TestCase):
    def test_unique_online_binding(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        primary = base / "data/harness.db"
        ctx = SimpleNamespace(request_context=SimpleNamespace(meta={"threadId": "demo"}))
        self.enterContext(patch.object(instances, "FLEET", base))
        self.enterContext(patch.object(instances, "registry", return_value={"release2": 18002}))
        self.enterContext(patch("agentlink.host.config.database", return_value=primary))
        live = self.enterContext(patch.object(instances, "live_port", side_effect={"release":18001, "release2":18002}.get))
        for name in ("release2", "release"):
            path = instances.directory(name) / "data/harness.db"
            path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path)) as db:
                db.executescript("""
                    CREATE TABLE codex_tree_sessions(thread_id, session_id, token);
                    CREATE TABLE agent_session_tree_members(session_id, root_id);
                    CREATE TABLE codex_tree_groups(root_id, desktop_root, desktop_children);
                    INSERT INTO codex_tree_sessions VALUES('demo', 's', 'fixture');
                    INSERT INTO agent_session_tree_members VALUES('s', 's');
                    INSERT INTO codex_tree_groups VALUES('s', 1, 1);
                """)
            if name == "release2":
                self.assertEqual(_desktop_session(None, primary, ctx)._port, 18002)
        with self.assertRaises(ToolError):
            _desktop_session(None, primary, ctx)
        live.side_effect = {"release":18001}.get
        self.assertEqual(_desktop_session(None, primary, ctx)._port, 18001)


class GracefulRestartTest(unittest.TestCase):
    def test_wait_cancel_and_drain(self):
        from threading import Event
        from agentlink.host.process_control import Lifecycle
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "tasks.db"
        db = self.enterContext(closing(sqlite3.connect(path, isolation_level=None)))
        db.executescript("""
            CREATE TABLE agent_tasks(status);
            CREATE TABLE conversations(status);
            INSERT INTO agent_tasks VALUES('running');
        """)
        stopped = Event()
        server = SimpleNamespace(server_port=18765, shutdown=stopped.set)
        target = SimpleNamespace(port=18765, database=path.resolve())
        gate = Lifecycle(path)

        def request(action):
            return gate.request(server, target, dict(action=action, generation=gate.generation))[0]

        self.assertEqual(request("restart"), 202)
        self.assertFalse(stopped.wait(.9))
        self.assertEqual(gate.status()["remaining"], 1)
        self.assertEqual(request("cancel"), 200)
        db.execute("UPDATE agent_tasks SET status='completed'")
        self.assertFalse(stopped.wait(.7))
        self.assertEqual(request("restart"), 202)
        self.assertTrue(stopped.wait(3))
        self.assertEqual(gate.restart, target)
