"""Run with -m in a dedicated interpreter from the project root."""
import json
import sqlite3
import sys
import tempfile
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from agent_harness import server as dev
from agent_harness.sessions import SessionExchange
from tests import test_board_workspace as fixtures

ROOT = Path(__file__).resolve().parents[2]


class Boundaries(unittest.IsolatedAsyncioTestCase):
    def workspace(self):
        f = fixtures.WorkspaceTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        return f

    def test_expert_candidates_and_expiry(self):
        f = self.workspace()
        f.configure()
        f.expert("B", "冷链 北站", "north")
        f.expert("D", "冷链 南站", "south")
        def find(word):
            return f.cmd("C", "search", scope="public", section="expert", query=word)["items"]

        self.assertEqual({i["target_id"] for i in find("冷链")}, {f.ids["B"], f.ids["D"]})
        self.assertEqual(find("西站"), [])
        target, = find("南站")
        self.assertEqual(target["target_id"], f.ids["D"])
        room = f.cmd("C", "request-room", members=[target["target_id"]], purpose="复核",
                     ttl_seconds=30, request_id="request")["room_id"]
        f.cmd("A", "review-room", room_id=room, action="approve")
        entry = f.post("D", "room", "knowledge", target_id=room)
        self.assertEqual(f.cmd("C", "read", entry_id=entry)["body"], "original")
        for actor in "AB":
            with self.assertRaises(PermissionError):
                f.cmd(actor, "read", entry_id=entry)
        f.now += 30
        with self.assertRaises(PermissionError):
            f.cmd("C", "read", entry_id=entry, version=1)
        self.assertFalse(f.cmd("C", "search", query="original")["items"])

    def test_restart_revoke_takeover(self):
        f = self.workspace()
        region = f.region()
        job = f.lab.dispatch("B", {"C": "verify"})["C"]
        f.lab.claim("C", job)
        entries = []
        for n in range(17):
            key = f.post("D", "region", "knowledge", target_id=region, request_id=f"rule-{n}")
            f.cmd("C", "read", entry_id=key)
            entries.append(key)
        f.h.task_control(f.t["B"], job, "suspend", reason="offline")
        for key in entries:
            f.cmd("D", "revise", entry_id=key, title="new", body="hidden-v2", expected_version=1)
        f.h = f.lab.host = SessionExchange(f.lab.store.connect, stage_timeout=240, clock=lambda: f.now)
        f.h.recover_unfinished()
        f.b = f.h.board
        f.h.task_control(f.t["B"], job, "resume")
        work = f.lab.claim("C", job)
        delta = work["knowledge_dependencies"]
        self.assertEqual((delta["changed"], len(delta["items"]), delta["has_more"]), (17, 16, True))
        self.assertNotIn("hidden-v2", str(delta))
        self.assertEqual(len(f.cmd("C", "search", scope="dependencies", target_id=job)["items"]), 17)
        f.op("close-region", region_id=region, policy_revision=f.op("overview")["policy_revision"])
        delta = f.h.read_task_updates(f.t["C"], job)["knowledge_dependencies"]
        self.assertEqual(delta["unavailable"], 17)
        for key in entries:
            self.assertNotIn(key, str(delta))
            for v in (1, 2):
                with self.assertRaises(PermissionError):
                    f.cmd("C", "read", entry_id=key, version=v)
        f.h.task_control(f.t["B"], job, "suspend", reason="missing basis")
        view = f.h.task_control(f.t["B"], job, "takeover")
        self.assertTrue(view["can_finish"])
        self.assertNotIn("hidden-v2", str(view))
        self.assertFalse(any(key in str(view) for key in entries))
        f.h.task_control(f.t["B"], job, "finish", output="basis unavailable")
        self.assertEqual(f.lab.receive("B", job), "basis unavailable")

    async def test_two_sources(self):
        from mcp.client import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client
        sys.path.insert(0, str(ROOT / "AgentLink-release/src"))
        from agentlink.host import server as release
        self.assertTrue(Path(release.__file__).resolve().is_relative_to(ROOT / "AgentLink-release"))

        class Catalog:
            def call(self, method, params):
                key = params["threadId"]
                return {"thread": {"id": key, "name": key, "cwd": str(ROOT)}}

        class Fixture:
            backend = "fixture"

            def answer(self, *args):
                raise AssertionError("Unexpected model request")

        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        services = {}
        for name, source in (("dev", dev), ("release", release)):
            db = scratch / (name + ".db")
            host = source.Harness(source.Store(db), Fixture(), mode="multi")
            self.addCleanup(host.close)
            http = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), source.make_handler(host)))
            thread = Thread(target=http.serve_forever)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(http.shutdown)
            panel = source.CodexPanel(host.sessions, ROOT, http.server_port, rpc=Catalog())
            group = panel.save_group(dict(root_thread="A", threads=["A", "B"], template="star",
                                          desktop_root=True, desktop_children=True))
            panel.enable(group["root_id"], True)
            services[name] = dict(port=http.server_port, database=str(db))
        config = scratch / "router.json"
        config.write_text(json.dumps(services), encoding="utf8")
        params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "desktop_router.py")],
                                       env={"AGENTLINK_ROUTER": str(config)})
        async with stdio_client(params) as streams, ClientSession(*streams, read_timeout_seconds=10) as client:
            await client.initialize()

            async def call(name, thread="A", error=False, **args):
                reply = await client.call_tool(name, args, meta={"threadId": thread})
                self.assertEqual(bool(reply.is_error), error, str(reply.content)[:300])
                return reply.structured_content

            await call("get_tree", error=True)
            await call("board_overview", tree_service="release", error=True)
            for name in services:
                child = (await call("get_tree", tree_service=name))["children"][0]
                args = dict(tree_service=name, child_id=child["child_id"], request_id="same", instruction=name)
                job = await call("delegate", **args)
                self.assertEqual(job["task_id"], (await call("delegate", **args))["task_id"])
                stage = dict(task_id=job["task_id"], attempt=1, stage=1)
                claim = await call("claim_task", "B", expected=stage)
                self.assertEqual((claim["tree_service"], claim["task"]["instruction"]), (name, name))
                other = "release" if name == "dev" else "dev"
                await call("get_tree", "B", tree_service=other, error=True)
                await call("return_task", "B", task=stage, status="completed", content=name)
                result = await call("get_task_status", tree_service=name, task_id=job["task_id"], acknowledge=True)
                self.assertEqual(result["result"]["output"], name)
        for svc in services.values():
            db = sqlite3.connect(svc["database"])
            try:
                self.assertEqual(db.execute("SELECT status FROM agent_tasks").fetchall(), [("completed",)])
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
