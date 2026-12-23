import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from agent_harness.core import Harness, Store
from agent_harness.server import agent_mode_from_environment, communication_topology_from_environment, make_handler


class FakeModel:
    backend = "test"
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []
        self.parallel_barrier = None
        self.fail = False
        self.override = None

    def answer(self, role, prompt):
        with self.lock:
            self.calls.append((role, prompt))
        if self.fail:
            raise RuntimeError("private backend detail")
        if self.override is not None:
            output = self.override(role, prompt)
            if output is not None:
                return output
        if self.parallel_barrier and ("起草分析提纲" in prompt
                                      or "资料整理助手" in role
                                      or "审核助手" in role):
            self.parallel_barrier.wait(timeout=3)
        if "资料整理助手" in role:
            return "research-result"
        if "审核助手" in role:
            return "review-result"
        if "分析主管" in role:
            if "起草分析提纲" in prompt:
                return "analyst-outline"
            return "analyst-result"
        return "final-answer"


class IntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.model = FakeModel()
        self.store = Store(Path(self.temp.name) / "test.db")
        self.harness = Harness(self.store, self.model, "multi")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.harness))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:" + str(self.server.server_port)

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.harness.close()
        self.temp.cleanup()

    def request(self, path, data=None):
        request = urllib.request.Request(self.url + path, data=None if data is None else json.dumps(data).encode(), headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def test_tree_handoff_parallel_and_kept_in_memory(self):
        self.model.parallel_barrier = threading.Barrier(3)
        question = "如何合作？"
        status, result = self.request("/ask", {"question": question})
        self.assertEqual(status, 200)
        self.assertEqual(result["answer"], "final-answer")
        self.assertEqual(result["agent_results"], {})
        self.assertEqual(len(self.model.calls), 5)
        for role, prompt in self.model.calls:
            self.assertNotIn(question, role)
            self.assertIn(question, prompt)
            self.assertIn("本次任务", prompt)
        [(draft_role, draft_prompt)] = [
            (role, prompt) for role, prompt in self.model.calls[:3] if "分析主管" in role
        ]
        self.assertNotIn("research-result", draft_prompt)
        self.assertNotIn("review-result", draft_prompt)
        analyst_role, analyst_prompt = self.model.calls[3]
        self.assertIn("分析主管", analyst_role)
        self.assertEqual(analyst_role, draft_role)
        self.assertIn("analyst-outline", analyst_prompt)
        self.assertIn("research-result", analyst_prompt)
        self.assertIn("review-result", analyst_prompt)
        main_role, main_prompt = self.model.calls[4]
        self.assertIn("主助手", main_role)
        self.assertIn("analyst-result", main_prompt)
        self.assertNotIn("research-result", main_prompt)
        cid = result["conversation_id"]
        conversation = self.request("/conversations/" + cid)[1]
        self.assertEqual(conversation["status"], "completed")
        self.assertEqual(conversation["answer"], "final-answer")
        self.assertEqual(self.request("/conversations/" + cid + "/messages")[1]["messages"], [])
        status, _ = self.request("/messages", {"conversation_id": cid, "sender": "researcher", "recipient": "analyst", "content": "补充资料"})
        self.assertEqual(status, 409)

    def test_single_mode_calls_only_main_agent(self):
        self.harness.mode = "single"
        status, result = self.request("/ask", {"question": "你好"})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(result["agent_results"], {})
        self.assertEqual(self.store.messages(result["conversation_id"]), [])
        self.assertEqual(self.request("/health")[1]["agent_mode"], "single")
        self.assertEqual(self.request("/ask", {"question": "你好", "agents": ["analyst"]})[0], 400)
        self.assertEqual(len(self.model.calls), 1)

    def test_default_and_invalid_mode(self):
        harness = Harness(self.store, self.model)
        self.addCleanup(harness.close)
        self.assertEqual(harness.mode, "single")
        with self.assertRaises(ValueError):
            Harness(self.store, self.model, "typo")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(agent_mode_from_environment(), "single")
        with patch.dict(os.environ, {"AGENT_MODE": "multi"}):
            self.assertEqual(agent_mode_from_environment(), "multi")
        with patch.dict(os.environ, {"AGENT_MODE": "typo"}):
            with self.assertRaises(ValueError):
                agent_mode_from_environment()

    def test_communication_topology_configuration(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(communication_topology_from_environment(), "tree")
        with patch.dict(os.environ, {"AGENT_COMMUNICATION_TOPOLOGY": " GRAPH "}):
            self.assertEqual(communication_topology_from_environment(), "graph")
        with patch.dict(os.environ, {"AGENT_COMMUNICATION_TOPOLOGY": "invalid"}):
            with self.assertRaises(ValueError):
                communication_topology_from_environment()
        with self.assertRaises(ValueError):
            Harness(self.store, self.model, communication_topology="invalid")
        self.assertTrue(self.request("/health")[1]["communication_topology_implemented"])
        self.harness.communication_topology = "graph"
        health = self.request("/health")[1]
        self.assertEqual(health["configured_communication_topology"], "graph")
        self.assertTrue(health["communication_topology_implemented"])
        peers = self.request("/agents")[1]["agents"]
        names = {"researcher", "analyst", "reviewer"}
        self.assertEqual({peer["id"] for peer in peers}, names)
        for peer in peers:
            self.assertEqual(set(peer["peers"]), names - {peer["id"]})
        self.assertEqual(self.request("/ask", {"question": "hi", "agents": []})[0], 400)
        self.assertEqual(self.request("/messages", {})[0], 409)

    def test_graph_peer_review_in_memory(self):
        self.harness.communication_topology = "graph"
        barrier = threading.Barrier(3)
        question = "请对比两项设计"

        def override(role, prompt):
            name = next(name for name in ("researcher", "analyst", "reviewer") if name in role)
            self.assertNotIn(question, role)
            self.assertIn(question, prompt)
            if "对外回复" in prompt:
                self.assertTrue(all(f"review-{key}" in prompt for key in ("researcher", "analyst", "reviewer")))
                return "已汇总"
            barrier.wait(timeout=2)
            if "上轮成员意见" in prompt:
                self.assertTrue(all(f"draft-{key}" in prompt for key in ("researcher", "analyst", "reviewer")))
                return "review-" + name
            return "draft-" + name

        self.model.override = override
        status, result = self.request("/ask", {"question": question})
        self.assertEqual(status, 200)
        self.assertEqual(result["answer"], "已汇总")
        self.assertEqual(len(self.model.calls), 7)
        self.assertEqual(self.store.messages(result["conversation_id"]), [])
        self.assertEqual(result["agent_results"], {})
        self.harness.mode = "single"
        self.model.override = None
        self.assertEqual(self.request("/ask", {"question": question})[0], 200)
        self.assertEqual(len(self.model.calls), 8)

    def test_graph_clarification_and_late_results(self):
        self.harness.communication_topology = "graph"
        self.model.override = lambda *_: '{"status":"needs_clarification","question":"哪份数据？"}'
        status, result = self.request("/ask", {"question": "分析数据"})
        self.assertEqual((status, result["status"], result["answer"]), (200, "needs_clarification", "哪份数据？"))
        release = threading.Event()
        self.model.override = lambda role, _: release.wait(timeout=3) if "reviewer" in role else "ok"
        try:
            with patch.object(self.harness.graph, "_stage_timeout", 0.2):
                status, result = self.request("/ask", {"question": "任务"})
            self.assertEqual((status, result["agent_id"], result["stage_index"]), (504, "reviewer", 0))
            self.assertEqual(self.store.conversation(result["conversation_id"])["status"], "timeout")
        finally:
            release.set()

    def test_invalid_and_unknown(self):
        self.assertEqual(self.request("/ask", {"question": "", "agents": ["analyst"]})[0], 400)
        self.assertEqual(self.request("/ask", {"question": "hi", "agents": ["missing"]})[0], 400)
        self.assertEqual(self.request("/conversations/missing")[0], 404)
        self.harness.mode = "single"
        self.assertEqual(self.request("/messages", {"conversation_id": "missing", "sender": "main", "recipient": "analyst", "content": "hi"})[0], 404)

    def test_model_failure_recorded(self):
        self.model.fail = True
        status, body = self.request("/ask", {"question": "hi"})
        self.assertEqual(status, 500)
        self.assertNotIn("private backend detail", str(body))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM conversations").fetchone()[0], "failed")

    def test_tree_timeout_returns_504_with_saved_status(self):
        entered = threading.Event()
        release = threading.Event()

        def override(role, prompt):
            if "资料整理助手" in role:
                entered.set()
                release.wait(timeout=3)
                return "late result"
            return None

        self.model.override = override
        try:
            with patch.object(self.harness.tree, "_stage_timeout", 0.2):
                status, body = self.request("/ask", {"question": "hi"})
            self.assertEqual(status, 504)
            self.assertTrue(entered.is_set())
            self.assertEqual(body["status"], "timeout")
            self.assertEqual((body["agent_id"], body["stage_index"]), ("researcher", 0))
            self.assertEqual(self.store.conversation(body["conversation_id"])["status"], "timeout")
        finally:
            release.set()

    def test_parent_can_forward_clarification_to_user(self):
        def override(role, prompt):
            if "补充任务信息" in role:
                return '{"status":"needs_clarification","question":"请提供原始文件"}'
            if "审核助手" in role:
                return '{"status":"needs_clarification","question":"文件在哪里？"}'
            return None

        self.model.override = override
        status, body = self.request("/ask", {"question": "请检查文件"})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "needs_clarification")
        self.assertEqual(body["answer"], "请提供原始文件")
        self.assertEqual(self.store.conversation(body["conversation_id"])["status"], "needs_clarification")


if __name__ == "__main__":
    unittest.main()
