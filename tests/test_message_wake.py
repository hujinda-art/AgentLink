"""Shared notification contract for the development and release hosts."""

import tempfile
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from agentlink.host.core import Store
from agentlink.host.sessions import SessionExchange


class MessageWakeTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(
            Path(self.enterContext(tempfile.TemporaryDirectory())) / "mail.db"
        )
        self.now = 1000
        self.host = SessionExchange(
            self.store.connect, stage_timeout=60, clock=lambda: self.now
        )
        nodes = [self.host.register(n) for n in "ABC"]
        self.a, self.b, self.c = [n["token"] for n in nodes]
        self.aid, self.bid, self.cid = [n["session_id"] for n in nodes]

    def graph(self):
        self.gid = self.host.create_graph(
            self.a, [self.b, self.c], manager_id=self.aid
        )["graph_id"]

    def send(self, key="one"):
        self.host.graph.send(self.a, self.gid, 1, key, "private text", peer_id=self.bid)

    def pending(self, who=None):
        with self.host._transaction() as (db, _):
            return self.host._pending_delivery(db, who or self.bid)["expected"]

    def test_coalesce_and_claim_once(self):
        self.graph()
        self.send()
        self.send("two")
        key = self.pending()
        self.assertTrue(key["task_id"].startswith("mail-"))
        self.assertIsNone(self.host.claim(self.c, expected=key))
        with ThreadPoolExecutor(2) as pool:
            claimed = list(
                filter(
                    None,
                    pool.map(
                        lambda _: self.host.claim(
                            self.b, expected=key, include_skill=True
                        ),
                        range(2),
                    ),
                )
            )
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0]["kind"], "message_wake")
        self.assertEqual(len(claimed[0]["notifications"]), 2)
        self.assertNotIn("private text", str(claimed))
        self.assertIsNone(self.pending())
        self.assertEqual(len(self.host.graph.read_messages(self.b)["messages"]), 2)

    def test_ack_and_expiry(self):
        self.graph()
        self.send()
        key = self.pending()
        self.host.graph.read_messages(
            self.b, self.host.graph.read_messages(self.b)["next_after"]
        )
        self.assertIsNone(self.host.claim(self.b, expected=key))
        self.send("fresh")
        self.now += self.host._unread_payload_ttl + 1
        self.assertIsNone(self.pending())

    def test_removed_route(self):
        self.graph()
        self.send()
        key = self.pending()
        self.host.configure_graph(
            self.a,
            "custom",
            [
                {"source_id": self.aid, "target_id": self.cid},
                {"source_id": self.cid, "target_id": self.bid},
            ],
            1,
        )
        self.assertIsNone(self.host.claim(self.b, expected=key))

    def test_active_task_defers_mail(self):
        self.graph()
        self.host.graph.request(
            self.a,
            [{"peer_id": self.bid, "instruction": "check"}],
            self.gid,
            1,
            "request",
        )
        t = self.host.claim(self.b)
        self.send()
        self.assertIsNone(self.pending())
        self.host.result(self.b, t["task_id"], 1, "completed", "done", stage=1)
        self.assertTrue(self.pending()["task_id"].startswith("mail-"))

    def test_tree_question_and_result(self):
        self.host.create_tree(self.a, [self.b], "star")
        self.host.delegate(self.a, self.bid, "check")
        t = self.host.claim(self.b)
        self.host.send_task_message(self.b, t["task_id"], "question", "ready?")
        notice = self.host.claim(
            self.a, expected=self.pending(self.aid), include_skill=True
        )
        self.assertEqual(notice["notifications"][0]["event"], "task_message")
        self.host.result(self.b, t["task_id"], 1, "completed", "done", stage=1)
        key = self.pending(self.aid)
        self.assertTrue(key["task_id"].startswith("mail-"))
        self.host.task_status(self.a, t["task_id"], acknowledge=True)
        self.assertIsNone(self.host.claim(self.a, expected=key))

    def test_partial_dispatch_and_resume(self):
        self.graph()
        self.host.node_control(self.c, "suspend", "manual")
        ctx = self.host.collaboration_context(self.a)
        self.assertEqual(ctx["graph_id"], self.gid)
        command = dict(
            graph_id=self.gid,
            revision=ctx["revision"],
            request_id="partial",
            tasks=[
                dict(target_id=i, instruction="check") for i in (self.bid, self.cid)
            ],
            dispatch_policy="best_effort",
        )
        reply = self.host.dispatch_task(self.a, command)
        self.assertEqual(reply["status"], "partial")
        self.assertEqual(reply, self.host.dispatch_task(self.a, command))
        self.assertEqual(self.host.claim(self.b)["workspace_access"], "read")
        command.update(
            request_id="later",
            dispatch_policy="wait_available",
            tasks=command["tasks"][1:],
        )
        queued = self.host.dispatch_task(self.a, command)["tasks"][0]
        self.assertEqual(queued["status"], "suspended")
        self.host.node_control(self.c, "resume")
        self.assertEqual(self.host.claim(self.c)["task_id"], queued["task_id"])

    def test_hybrid_notice_survives_restart(self):
        self.gid = self.host.create_graph(
            self.a,
            [self.b, self.c],
            "custom",
            [{"source_id": self.aid, "target_id": self.bid}],
            self.aid,
            topology="hybrid",
            links=[{"parent_id": self.aid, "child_id": self.cid}],
        )["graph_id"]
        self.send()
        key = self.pending()
        self.host = SessionExchange(
            self.store.connect, stage_timeout=60, clock=lambda: self.now
        )
        self.assertEqual(self.pending(), key)
        self.assertEqual(self.host.claim(self.b, expected=key)["kind"], "message_wake")

    def test_delivery_policy(self):
        self.host.create_tree(self.a, [self.b, self.c], "chain")
        t = self.host.delegate(self.a, self.bid, "check")
        b = self.host.claim(self.b)
        for policy in ("private", "share_upstream"):
            sub = self.host.delegate(
                self.b,
                self.cid,
                "check",
                background=True,
                delivery_policy=policy,
                upstream={k: b[k] for k in ("task_id", "attempt", "stage")},
            )
            self.host.claim(self.c)
            self.host.result(self.c, sub["task_id"], 1, "completed", policy, stage=1)
        status = self.host.task_status(self.a, t["task_id"])
        self.assertEqual(
            [i["output"] for i in status["shared_results"]], ["share_upstream"]
        )
        self.host.node_control(self.b, "suspend", "manual")
        view = self.host.task_control(self.a, t["task_id"], "takeover")
        self.assertNotIn("private", str(view["subtask_results"]))

    def test_http_dispatch_and_notification(self):
        from http.server import ThreadingHTTPServer
        from threading import Thread
        from agentlink.host.core import Harness
        from agentlink.host.model import Model
        from agentlink.host.server import make_handler
        from agentlink.sessions.client import SessionClient

        harness = Harness(self.store, Model())
        self.addCleanup(harness.close)
        self.host = harness.sessions
        self.graph()
        server = self.enterContext(
            ThreadingHTTPServer(("127.0.0.1", 0), make_handler(harness))
        )
        thread = Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        a = SessionClient(server.server_port, self.a)
        b = SessionClient(server.server_port, self.b)
        ctx = a.request("/collaboration-context", {})
        params = dict(graph_id=self.gid, revision=ctx["revision"])
        job = a.request(
            "/dispatch-task",
            dict(
                **params,
                request_id="batch",
                tasks=[dict(target_id=self.bid, instruction="test")],
            ),
        )
        self.assertEqual(job["tasks"][0]["status"], "queued")
        a.request(
            "/graph/send",
            dict(**params, peer_id=self.cid, request_id="send", text="value"),
        )
        c = SessionClient(server.server_port, self.c)
        expected = self.pending(self.cid)
        notice = c.request("/claim", dict(expected=expected, include_skill=True))[
            "task"
        ]
        self.assertEqual(notice["kind"], "message_wake")
        self.assertIn("message_wake", notice["skill"]["body"])
        self.assertEqual(
            c.request("/graph/messages", {})["messages"][0]["text"], "value"
        )
        task = b.request("/claim", dict(expected=self.pending()))["task"]
        self.assertEqual(task["workspace_access"], "read")

    def test_read_before_wake_removes_native_receipt(self):
        self.host.create_tree(self.a, [self.b], "star")
        job = self.host.delegate(self.a, self.bid, "check")
        self.host.claim(self.b)
        self.host.send_task_message(self.b, job["task_id"], "question", "ready?")
        key = self.pending(self.aid)["task_id"]
        with self.host._transaction() as (db, _):
            db.execute("INSERT INTO message_native_wakes(task_id) VALUES (?)", (key,))
        self.host.read_task_updates(self.a, job["task_id"])
        self.assertIsNone(self.pending(self.aid))
        with self.host._transaction() as (db, _):
            self.assertIsNone(db.execute(
                "SELECT 1 FROM message_native_wakes WHERE task_id=?", (key,)
            ).fetchone())
