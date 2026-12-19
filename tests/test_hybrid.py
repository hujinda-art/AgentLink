"""Hybrid collaboration contracts with a real SQLite store and isolated sessions."""

import tempfile
import unittest
from pathlib import Path

from agentlink.host.core import Store
from agentlink.host.sessions import SessionExchange, SessionConflict
from agentlink.host.session_topology import hybrid_routes


def stage(task):
    return {k: task[k] for k in ("task_id", "attempt", "stage")}


class HybridTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())) / "test.db")
        self.now = 100
        self.host = SessionExchange(self.store.connect, stage_timeout=25, clock=lambda: self.now)
        nodes = [self.host.register(name) for name in "ABCD"]
        self.ids = [n["session_id"] for n in nodes]
        self.tokens = [n["token"] for n in nodes]
        a, b, c, d = self.ids
        self.links = [{"parent_id": a, "child_id": b}, {"parent_id": b, "child_id": c}]
        self.edges = [{"source_id": c, "target_id": d}, {"source_id": d, "target_id": a}]
        self.gid = self.host.create_graph(self.tokens[0], self.tokens[1:], "custom", self.edges, a,
                                          topology="hybrid", links=self.links)["graph_id"]

    def request(self, sender, target, upstream=None, key="test", budget=60):
        item = {"peer_id": self.ids[target], "instruction": "test", "task_timeout_seconds": budget}
        return self.host.graph.request(self.tokens[sender], [item], self.gid, 1, key, upstream)

    def test_forest_constraints(self):
        a, b, c, d = self.ids
        for parent, child in ((d, b), (c, a), (a, a), (d, "unknown")):
            with self.assertRaises(ValueError):
                hybrid_routes(self.ids, self.links + [{"parent_id": parent, "child_id": child}], [])
        for edges in (self.edges * 2, [{"source_id": a, "target_id": c}]):
            with self.assertRaises(ValueError):
                hybrid_routes(self.ids, self.links, edges)

    def test_restart_and_routing(self):
        h = SessionExchange(self.store.connect, stage_timeout=25)
        a, b, c, d = self.ids
        ta, tb, tc, td = self.tokens
        view = h.graph.describe(tb)
        self.assertEqual(view["parent_id"], a)
        self.assertEqual(view["children"][0]["session_id"], c)
        self.assertEqual(view["message_only"], [a])
        self.assertEqual(h.graph.describe(td)["peers"][0]["relation"], "peer")
        for sender, target in ((1, 0), (0, 2), (1, 3)):
            with self.assertRaises(PermissionError):
                self.request(sender, target)
        h.graph.send(tb, self.gid, 1, "ping", "上行", peer_id=a)
        self.assertEqual(h.graph.read_messages(ta)["messages"][0]["text"], "上行")
        self.assertCountEqual(h.graph.send(tb, self.gid, 1, "all", "广播", broadcast=True)["recipients"], [a, c])
        self.assertEqual(h.collaboration_skill(tb)["name"], "hybrid-session-collaboration")

    def test_mixed_cycle_deadline_and_return(self):
        first = self.request(0, 1, budget=35)
        self.assertEqual(first, self.request(0, 1, budget=35))
        stages = []
        for index in [1, 2, 3]:
            task = self.host.claim(self.tokens[index], include_skill=True)
            self.assertEqual(task["topology"], "hybrid")
            self.assertEqual(task["skill"]["name"], "hybrid-session-collaboration")
            self.assertEqual(task["topic_id"], first["topic_id"])
            self.assertLessEqual(task["remaining_seconds"], 35)
            stages.append(stage(task))
            if index < 3:
                self.request(index, index + 1, stages[-1])
        with self.assertRaisesRegex(SessionConflict, "循环"):
            self.request(3, 0, stages[-1])
        for i in (3, 2, 1):
            current = stages[i-1]
            self.host.result(self.tokens[i], current["task_id"], 1, "completed", "ok")
            status = self.host.task_status(self.tokens[i-1], current["task_id"], acknowledge=True)
            self.assertEqual(status["result"]["output"], "ok")

    def test_manager_cannot_take_over_independent_peer_request(self):
        ta, tb, tc, td = self.tokens
        task = self.request(2, 3)["tasks"][0]["task_id"]
        self.host.claim(td)
        self.now += 26
        self.assertEqual(self.host.task_status(tc, task)["status"], "overdue")
        with self.assertRaises(PermissionError):
            self.host.task_control(ta, task, "takeover")
        self.assertTrue(self.host.task_control(tc, task, "takeover")["can_finish"])
        self.host.task_control(tc, task, "finish", output="已接管")
        self.assertEqual(self.host.task_status(tc, task)["result"]["output"], "已接管")
        next_task = self.request(0, 1, key="timeout")["tasks"][0]["task_id"]
        work = self.host.claim(tb)
        self.now = work["hard_deadline_at"] + 1
        self.assertEqual(self.host.task_status(ta, next_task)["status"], "overall_timeout")

    def test_change_relation_invalidates_queued_task(self):
        ta, tb, tc, td = self.tokens
        a, b, c, d = self.ids
        job = self.request(0, 1)["tasks"][0]
        with self.assertRaises(PermissionError):
            self.host.configure_graph(tb, "custom", [], 1, graph_id=self.gid, links=[])
        with self.assertRaises(ValueError):
            self.host.configure_graph(ta, "custom", [], 1, graph_id=self.gid)
        self.host.configure_graph(ta, "custom", [{"source_id": a, "target_id": b}], 1,
                                  graph_id=self.gid, links=[])
        self.assertEqual(self.host.task_status(ta, job["task_id"])["status"], "cancelled")
        self.assertEqual(self.host.graph.describe(tb)["peers"][0]["relation"], "peer")
