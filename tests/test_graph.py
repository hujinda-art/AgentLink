import json
import io
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from agent_harness.core import Harness, Store
from agent_harness.model import Model
from agent_harness.server import make_handler
from agent_harness.sessions import DispatchRequestConflict, SessionConflict, SessionExchange, TopologyChanged
from agent_sessions import GRAPH_SKILL_NAME, SESSION_SKILL_NAME, SESSION_SKILL_PATH
from agent_sessions.__main__ import main as session_command
from agent_sessions.client import SessionAgent, SessionClient, SessionRequestError
from agent_tree.skills import NodeSkill


def stage(claim):
    return {key: claim[key] for key in ("task_id", "attempt", "stage")}


class GraphTest(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.store = Store(Path(scratch) / "graph.db")
        self.now = 100
        self.exchange = SessionExchange(self.store.connect, stage_timeout=10, queue_timeout=12,
                                        inbox_capacity=2, clock=lambda: self.now, consumed_payload_ttl=2,
                                        unread_payload_ttl=20)
        self.graph = self.exchange.graph
        members = [self.exchange.register(label) for label in "ABCDE"]
        self.ids = {m["label"]: m["session_id"] for m in members}
        self.a, self.b, self.c, self.d, self.outside = [m["token"] for m in members]
        group = self.exchange.create_graph(self.a, [self.b, self.c, self.d], "ring", manager_id=self.ids["B"])
        self.gid = group["graph_id"]

    def request(self, token, recipients, key, upstream=None, revision=1):
        return self.graph.request(token, [{"peer_id": self.ids[label], "instruction": "help " + label}
                                          for label in recipients], self.gid, revision, key, upstream)

    def test_ring_mesh_and_custom_authority(self):
        info = self.graph.describe(self.a)
        self.assertFalse(info["can_manage_graph"])
        self.assertEqual({node["label"] for node in info["peers"]}, {"B", "D"})
        self.assertEqual(len(info["edges"]), 4)
        self.assertIsNone(self.exchange.snapshot(self.b)["parent_id"])
        self.assertEqual(self.exchange.snapshot(self.b)["children"], [])
        with self.assertRaises(PermissionError):
            self.exchange.configure_tree(self.a, "star", [], [], 1)
        with self.assertRaises(PermissionError):
            self.exchange.configure_graph(self.a, "mesh", [], 1)
        with self.assertRaises(TopologyChanged):
            self.exchange.delegate(self.b, self.ids["A"], "wrong mode")
        with self.assertRaises(PermissionError):
            self.request(self.a, "BC", "invalid")
        self.assertIsNone(self.exchange.claim(self.b))
        with self.assertRaises(SessionConflict):
            self.exchange.change_binding(self.d, self.outside, bind=True)
        self.assertEqual(len(self.exchange.configure_graph(self.b, "mesh", [], 1)["edges"]), 6)
        with self.assertRaises(TopologyChanged):
            self.request(self.a, "B", "stale")
        edge = {"source_id": self.ids["C"], "target_id": self.ids["A"]}
        for invalid in [[edge, edge], [dict(edge, target_id=self.ids["C"])], [dict(edge, target_id=self.ids["E"])]]:
            with self.assertRaises(ValueError):
                self.exchange.configure_graph(self.b, "custom", invalid, 2)
        self.exchange.configure_graph(self.b, "custom", [edge], 2)
        self.assertEqual(self.graph.describe(self.b)["peers"], [])
        self.assertEqual(self.graph.describe(self.c)["peers"][0]["label"], "A")
        reopened = SessionExchange(self.store.connect, stage_timeout=3)
        self.assertEqual(reopened.graph.describe(self.a)["revision"], 3)
        self.assertEqual(reopened.graph.describe(self.a)["peers"][0]["label"], "C")

    def test_peer_messages_atomic_broadcast_deduplication_and_capacity(self):
        with self.assertRaises(PermissionError):
            self.graph.send(self.a, self.gid, 1, "remote", "not a peer", peer_id=self.ids["C"])
        with self.assertRaises(PermissionError):
            self.graph.describe(self.outside)
        with ThreadPoolExecutor(max_workers=4) as pool:
            sent = list(pool.map(lambda _: self.graph.send(self.b, self.gid, 1, "notify", "通知", broadcast=True),
                                 range(4)))
        self.assertEqual(len({item["message_id"] for item in sent}), 1)
        with self.assertRaises(DispatchRequestConflict):
            self.graph.send(self.b, self.gid, 1, "notify", "different", broadcast=True)
        self.assertEqual(self.graph.read_messages(self.d)["messages"], [])
        result = self.graph.read_messages(self.a)
        self.assertEqual([m["text"] for m in result["messages"]], ["通知"])
        self.assertEqual(self.graph.read_messages(self.c)["messages"][0]["message_id"], sent[0]["message_id"])
        with self.assertRaises(ValueError):
            self.graph.read_messages(self.c, result["next_after"])
        self.graph.send(self.d, self.gid, 1, "second", "more", peer_id=self.ids["A"])
        with self.assertRaises(SessionConflict):
            self.graph.send(self.b, self.gid, 1, "third", "busy", broadcast=True)
        self.assertEqual(len(self.graph.read_messages(self.c)["messages"]), 1)
        self.assertEqual(self.graph.read_messages(self.a, result["next_after"])["messages"][0]["text"], "more")
        self.graph.send(self.b, self.gid, 1, "third", "busy", broadcast=True)
        self.now += 21
        self.exchange.prune_payloads()
        self.assertEqual(self.graph.describe(self.a)["unread_messages"], 0)
        self.assertEqual(self.graph.read_messages(self.c)["messages"], [])

    def test_peer_request_chain_and_independent_work(self):
        self.exchange.configure_graph(self.b, "mesh", [], 1)
        original = self.request(self.c, "A", "C-A", revision=2)
        self.assertEqual(original, self.request(self.c, "A", "C-A", revision=2))
        a = self.exchange.claim(self.a)
        self.assertEqual(a["requester_id"], self.ids["C"])
        self.assertEqual(a["topology"], "graph")
        peers = self.request(self.a, "BD", "A-BD", stage(a), revision=2)
        self.assertEqual(original["topic_id"], peers["topic_id"])
        self.assertEqual(self.exchange.task_status(self.c, a["task_id"])["status"], "running")
        b = self.exchange.claim(self.b)
        d = self.exchange.claim(self.d)
        with self.assertRaisesRegex(SessionConflict, "循环"):
            self.request(self.b, "C", "B-C", stage(b), revision=2)
        with self.assertRaisesRegex(SessionConflict, "upstream"):
            self.request(self.b, "C", "unscoped", revision=2)
        self.exchange.wait_task_updates(self.a, stage(a), progress="已完成自己的部分")
        self.exchange.result(self.d, d["task_id"], 1, "declined", "unavailable")
        resumed = self.exchange.claim(self.a)
        self.assertEqual(resumed["update_checkpoint"], "已完成自己的部分")
        self.assertEqual(resumed["task_updates"]["updates"][0]["event"], "declined")
        self.exchange.result(self.b, b["task_id"], 1, "completed", "done")
        updates = self.exchange.wait_task_updates(self.a, stage(resumed), resumed["task_updates"]["next_after"])
        self.assertEqual(updates["updates"][0]["content"]["output"], "done")
        self.exchange.result(self.a, a["task_id"], 1, "completed", "summary", stage=2)
        self.assertEqual(self.exchange.task_status(self.c, a["task_id"])["result"]["output"], "summary")

    def test_topic_wake_and_unrelated_message_isolation(self):
        request = self.request(self.a, "B", "request")
        b = self.exchange.claim(self.b)
        self.exchange.wait_task_updates(self.b, stage(b))
        self.graph.send(self.c, self.gid, 1, "other", "普通消息", peer_id=self.ids["B"])
        self.assertIsNone(self.exchange.claim(self.b))
        self.graph.send(self.c, self.gid, 1, "info", "同一主题", peer_id=self.ids["B"], topic_id=request["topic_id"])
        resumed = self.exchange.claim(self.b)
        self.assertEqual(resumed["task_updates"]["updates"][0]["content"]["text"], "同一主题")
        self.exchange.read_task_updates(self.b, b["task_id"], resumed["task_updates"]["next_after"])
        self.assertEqual([m["text"] for m in self.graph.read_messages(self.b)["messages"]], ["普通消息"])

    def test_sibling_cycle_is_blocked_but_same_topic_conversation_can_return(self):
        self.exchange.configure_graph(self.b, "mesh", [], 1)
        receipt = self.request(self.a, "BC", "parallel", revision=2)
        b, c = self.exchange.claim(self.b), self.exchange.claim(self.c)
        self.request(self.b, "C", "b-c", stage(b), revision=2)
        with self.assertRaisesRegex(SessionConflict, "循环"):
            self.request(self.c, "B", "c-b", stage(c), revision=2)
        self.graph.send(self.c, self.gid, 2, "reply", "可以讨论", topic_id=receipt["topic_id"], peer_id=self.ids["B"])
        self.assertEqual(self.graph.read_messages(self.b)["messages"][0]["text"], "可以讨论")
        self.exchange.result(self.c, c["task_id"], 1, "completed", "first")
        nested = self.exchange.claim(self.c)
        self.exchange.result(self.c, nested["task_id"], 1, "completed", "second")
        self.exchange.result(self.b, b["task_id"], 1, "completed", "done")
        self.assertEqual(self.exchange.inbox_flow(self.b)["unread"], 0)

    def test_mailbox_ack_does_not_steal_task_updates_or_allow_bad_cursor(self):
        receipt = self.request(self.a, "B", "ask")
        task = self.exchange.claim(self.b)
        with self.assertRaises(ValueError):
            self.exchange.wait_task_updates(self.b, stage(task), after=500000)
        self.exchange.wait_task_updates(self.b, stage(task), progress="等待回复")
        self.graph.send(self.c, self.gid, 1, "wake", "同一主题", topic_id=receipt["topic_id"], peer_id=self.ids["B"])
        mail = self.graph.read_messages(self.b)
        self.graph.read_messages(self.b, mail["next_after"])
        self.now += 3
        self.exchange.prune_payloads()
        self.assertFalse(any(e["event"] == "graph_message" for e in self.exchange.snapshot(self.b)["events"]))
        resumed = self.exchange.claim(self.b)
        self.assertEqual(resumed["task_updates"]["updates"][0]["content"]["text"], "同一主题")
        self.assertEqual(resumed["task_updates"]["next_after"], mail["next_after"])
        self.assertEqual(self.exchange.read_task_updates(self.b, task["task_id"], mail["next_after"])["updates"], [])

    def test_graph_backpressure_without_a_python_receiver(self):
        self.exchange._inbox_capacity = 1
        first = self.request(self.a, "BD", "two")
        b = self.exchange.claim(self.b)
        d = self.exchange.claim(self.d)
        self.exchange.result(self.b, b["task_id"], 1, "completed", "one")
        self.assertEqual(self.exchange.result(self.d, d["task_id"], 1, "completed", "two")["signal"], "busy")
        self.exchange.task_status(self.a, b["task_id"], acknowledge=True)
        self.assertEqual(self.exchange.result(self.d, d["task_id"], 1, "completed", "two")["status"], "completed")
        self.assertEqual(self.exchange.batch_status(self.a, first["batch_id"], acknowledge=True)["status"], "finished")
        self.request(self.a, "B", "clarify")
        b = self.exchange.claim(self.b)
        self.exchange.result(self.b, b["task_id"], 1, "needs_clarification", "用哪份？")
        self.exchange.clarify(self.a, b["task_id"], "第一份")
        self.assertEqual(self.exchange.claim(self.b)["attempt"], 2)

    def test_subtask_question_keeps_its_own_payload_and_sequence(self):
        self.request(self.a, "B", "start")
        b = self.exchange.claim(self.b)
        self.request(self.b, "C", "nested", stage(b))
        self.exchange.wait_task_updates(self.b, stage(b))
        c = self.exchange.claim(self.c)
        self.exchange.result(self.c, c["task_id"], 1, "needs_clarification", "用哪份？")
        self.exchange.send_task_message(self.c, c["task_id"], "note", "额外说明")
        resumed = self.exchange.claim(self.b)
        [question] = resumed["subtask_results"]
        self.assertEqual(question["content"]["question"], "用哪份？")
        self.exchange.clarify(self.b, c["task_id"], "第一份", upstream=stage(resumed), event_seq=question["event_seq"])
        self.assertEqual(self.exchange.task_status(self.a, b["task_id"])["status"], "running")

    def test_rewire_cancels_only_queued_requests_and_ends_descendants(self):
        req = self.request(self.a, "BD", "both")
        b = self.exchange.claim(self.b)
        sub = self.request(self.b, "C", "nested", stage(b))
        self.exchange.configure_graph(self.b, "custom", [], 1)
        self.assertEqual(self.exchange.batch_status(self.a, req["batch_id"])["tasks"][1]["status"], "cancelled")
        self.assertEqual(self.exchange.task_status(self.b, sub["tasks"][0]["task_id"])["status"], "cancelled")
        self.exchange.result(self.b, b["task_id"], 1, "completed", "original sender")
        self.assertEqual(self.exchange.batch_status(self.a, req["batch_id"])["status"], "finished")

    def test_soft_timeout_preserves_unfinished_branch(self):
        self.request(self.a, "B", "pending")
        b = self.exchange.claim(self.b)
        sub = self.request(self.b, "C", "nested", stage(b))
        self.now += 11
        self.assertEqual(self.exchange.task_status(self.a, b["task_id"])["status"], "overdue")
        self.assertEqual(self.exchange.task_status(self.c, sub["tasks"][0]["task_id"])["status"], "queued")

    def test_graph_unlink_requires_current_all_member_credentials_and_idle_sessions(self):
        with self.assertRaises(PermissionError):
            self.exchange.unlink_graph(self.a, [self.b, self.outside, self.d], self.gid, 1)
        with self.assertRaises(TopologyChanged):
            self.exchange.configure_graph(self.b, "mesh", [], 1, graph_id="previous-group")
        self.request(self.a, "B", "run")
        b = self.exchange.claim(self.b)
        with self.assertRaises(SessionConflict):
            self.exchange.unlink_graph(self.d, [self.b, self.c, self.a], self.gid, 1)
        self.exchange.result(self.b, b["task_id"], 1, "completed", "done")
        self.exchange.unlink_graph(self.d, [self.b, self.c, self.a], self.gid, 1)
        self.assertIsNone(self.exchange.tree(self.a))
        self.assertIsNone(self.exchange.tree(self.d))
        new = self.exchange.create_graph(self.b, [self.a])
        self.assertNotEqual(new["graph_id"], self.gid)
        with self.assertRaises(TopologyChanged):
            self.request(self.a, "B", "run")

    def test_full_mesh_concurrent_delivery_and_independent_group_isolation(self):
        self.exchange._inbox_capacity = 8
        members = [self.exchange.register(f"peer-{i}") for i in range(32)]
        origin, *workers = members
        tokens = [member["token"] for member in workers]
        with self.assertRaises(ValueError):
            self.exchange.create_graph(origin["token"], [*tokens, self.outside])
        group = self.exchange.create_graph(origin["token"], tokens)
        gid = group["graph_id"]
        self.assertEqual(len(group["edges"]), 496)
        self.assertEqual(len(self.graph.describe(origin["token"])["peers"]), 31)
        tasks = [{"peer_id": peer["session_id"], "instruction": peer["label"]} for peer in workers]
        with self.assertRaises(TopologyChanged):
            self.graph.request(self.a, tasks, gid, 1, "wrong-group")
        with self.assertRaises(PermissionError):
            self.graph.send(origin["token"], gid, 1, "wrong-peer", "private", peer_id=self.ids["D"])
        receipt = self.graph.request(origin["token"], tasks, gid, 1, "parallel")
        self.assertEqual(len(receipt["tasks"]), len(workers))
        self.assertEqual(self.graph.describe(self.a)["recent_tasks"], [])
        sent = self.graph.send(origin["token"], gid, 1, "all", "checked", broadcast=True)
        self.assertCountEqual(sent["recipients"], [peer["session_id"] for peer in workers])

        def claim(peer):
            task = self.exchange.claim(peer["token"])
            self.assertEqual(task["instruction"], peer["label"])
            return peer["token"], task["task_id"], task["instruction"]

        def finish(item):
            token, task_id, label = item
            return self.exchange.result(token, task_id, 1, "completed", label)["status"]

        with ThreadPoolExecutor(max_workers=12) as pool:
            pending = list(pool.map(claim, workers))
            for count in (8, 16, 24, 31):
                outcomes = list(pool.map(finish, pending))
                self.assertLessEqual(outcomes.count("completed"), 8)
                pending = [item for item, status in zip(pending, outcomes) if status == "buffered"]
                batch = self.exchange.batch_status(origin["token"], receipt["batch_id"], acknowledge=True)
                self.assertEqual(sum(item["status"] == "completed" for item in batch["tasks"]), count)
        self.assertFalse(pending)
        self.assertEqual(batch["status"], "finished")
        self.assertEqual([item["result"]["output"] for item in batch["tasks"]],
                         [peer["label"] for peer in workers])
        self.assertEqual(self.graph.describe(origin["token"])["result_inbox"]["unread"], 0)
        self.assertEqual(self.graph.read_messages(self.a)["messages"], [])


class GraphClientTest(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.scratch = Path(scratch)
        self.harness = Harness(Store(Path(scratch) / "graph.db"), Model())
        self.addCleanup(self.harness.close)
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.harness)))
        thread = Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.port = server.server_port
        self.auth = {label: self.harness.sessions.register(label) for label in "ABCD"}
        self.clients = {label: SessionClient(server.server_port, member["token"]) for label, member in self.auth.items()}
        self.clients["A"].request("/graph/create", {
            "member_tokens": [self.auth[label]["token"] for label in "BCD"],
            "manager_id": self.auth["A"]["session_id"],
        })
        self.skill = NodeSkill.from_file(SESSION_SKILL_NAME, SESSION_SKILL_PATH)

    def test_batch_utf8_size_and_preflight(self):
        client = self.clients["A"]
        graph = client.request("/graph")
        receipt = client.dispatch("/graph/request", {
            "graph_id": graph["graph_id"], "revision": graph["revision"],
            "tasks": [{"peer_id": peer["session_id"], "binding_id": peer["binding_id"],
                       "instruction": "核对", "context": "测" * 8000} for peer in graph["peers"]],
        })
        self.assertEqual(len(receipt["tasks"]), 3)
        with self.assertRaises(SessionRequestError) as exc:
            client.request("/delegate-many", {"tasks": [{"context": "测" * 360000}]})
        self.assertEqual(exc.exception.status, 413)

    def test_python_strict_tools_respect_peer_policy_and_identity(self):
        case = self
        host = self.harness.sessions
        ids = {key: value["session_id"] for key, value in self.auth.items()}
        run = host.board.operator(ids["A"], 1, "open", peer_tasks=False, admin_id=ids["D"])

        class PeerModel:
            supports_skill_tools = True

            def choose_action(self, system, prompt, tools, *, tool_result=None):
                if tool_result is None:
                    return {"name": "load_skill", "arguments": {"name": GRAPH_SKILL_NAME}, "tool_call_id": "load"}
                case.assertIn("Strict 协作黑板", tool_result[1])
                body = json.loads(prompt)
                names = {tool["function"]["name"] for tool in tools}
                case.assertNotIn("broadcast_message", names)
                case.assertNotIn("request_collaboration", names)
                case.assertIn("send_peer_message", names)
                case.assertEqual("board_review_room" in names, body["graph"]["session_id"] == ids["D"])
                case.assertEqual(body["board"]["run_id"], run["run_id"])
                if body["graph"]["session_id"] == ids["A"]:
                    return {"name": "board_publish", "arguments": {"run_id": run["run_id"], "target_id": ids["B"],
                        "scope": "direct", "section": "exchange", "title": "版本", "body": "请确认文档版本"}}
                if body["graph"]["session_id"] == ids["B"]:
                    [ref] = body["board"]["unread_refs"]
                    case.assertNotIn("请确认文档版本", prompt)
                    return {"name": "board_read", "arguments": {"run_id": run["run_id"], **ref}}
                return {"name": "board_overview", "arguments": {}}

        a, b, d = [SessionAgent(self.clients[label], PeerModel(), self.skill) for label in "ABD"]
        self.assertIn("entry_id", a.turn("请确认版本")["answer"])
        self.assertEqual(b.turn("查看最新未读")["answer"]["body"], "请确认文档版本")
        admin = d.turn("查看审批队列")["answer"]
        self.assertIn("admin_instructions", admin)
        self.assertEqual(admin["unread"], 0)

    def test_python_adapter_dynamic_skill_and_first_result(self):
        case = self
        ids = {key: value["session_id"] for key, value in self.auth.items()}

        class PeerModel:
            supports_skill_tools = True

            def __init__(self, label):
                self.label = label

            def choose_action(self, system, prompt, tools, *, tool_result=None):
                case.assertIn(GRAPH_SKILL_NAME, system)
                case.assertNotIn(SESSION_SKILL_NAME, system)
                case.assertNotIn("# Graph 平级协作", system)
                if tool_result is None:
                    return {"name": "load_skill", "arguments": {"name": GRAPH_SKILL_NAME}, "tool_call_id": "load"}
                case.assertIn("# Graph 平级协作", tool_result[1])
                body = json.loads(prompt)
                names = {tool["function"]["name"] for tool in tools}
                case.assertNotIn("delegate", names)
                case.assertEqual("configure_graph" in names, self.label == "A")
                case.assertEqual(body["graph"]["session_id"], ids[self.label])
                if self.label == "A":
                    return {"name": "request_collaboration", "arguments": {
                        "tasks": [{"peer_id": ids["B"], "instruction": "请核对"}]}}
                task = body["task"]
                if task["stage"] == 2:
                    case.assertEqual(task["update_checkpoint"], "完成独立工作")
                    [update] = task["task_updates"]["updates"]
                    case.assertEqual(update["content"]["output"], "D的回包")
                    return {"name": "submit_result", "arguments": {"output": "B与D联合核对"}}
                actions = task.get("recent_actions", [])
                if not actions:
                    return {"name": "request_collaboration", "arguments": {
                        "tasks": [{"peer_id": ids[key], "instruction": "复核"} for key in "CD"]}}
                if len(actions) == 1:
                    case.assertEqual(actions[0]["response"]["topic_id"], task["topic_id"])
                    return {"name": "send_peer_message", "arguments": {"peer_id": ids["A"], "text": "已派发"}}
                return {"name": "wait_task_updates", "arguments": {"after": 0, "progress": "完成独立工作"}}

            def answer(self, system, prompt):
                return json.loads(prompt)["child_event"]["content"]["output"]

        a, b = [SessionAgent(self.clients[label], PeerModel(label), self.skill) for label in "AB"]
        receipt = a.turn("请协作核对")["answer"]
        self.assertEqual(b.step()["status"], "waiting_subtask")
        mail = self.clients["A"].request("/graph/messages", {})
        self.assertEqual(mail["messages"][0]["topic_id"], receipt["topic_id"])
        d = self.clients["D"].request("/claim", {})["task"]
        self.clients["D"].request("/result", {**stage(d), "status": "completed", "content": "D的回包"})
        self.assertEqual(b.step()["status"], "completed")
        self.assertIsNone(self.clients["C"].request("/claim", {})["task"])
        events = self.clients["A"].request("/inbox")["events"]
        result = next(event for event in events if event["event"] == "completed")
        self.assertEqual(a.resume(result, ids["A"])["answer"], "B与D联合核对")

    def test_manual_peer_lookup_and_mailbox(self):
        agent = SessionAgent(self.clients["B"], Model(), self.skill)
        with self.assertRaises(ValueError):
            agent.request_peer("missing", "test")
        receipt = agent.request_peer("A", "hello")
        task = self.clients["A"].request("/claim", {})["task"]
        self.assertEqual(task["task_id"], receipt["tasks"][0]["task_id"])
        self.assertEqual(task["instruction"], "hello")

    def test_cli_create_configure_and_remove(self):
        def cli(*args):
            output = io.StringIO()
            with patch("agent_sessions.__main__.load_credentials", side_effect=lambda label, _: self.auth[label]), \
                    patch("sys.argv", ["agent_sessions", "--port", str(self.port), "graph", *args]), redirect_stdout(output):
                session_command()
            self.assertNotIn(self.auth["A"]["token"], output.getvalue())
            return output.getvalue()

        self.assertEqual(json.loads(cli("unlink", "A", "B", "C", "D"))["status"], "unlinked")
        cli("create", "B", "C", "A", "D", "--template", "ring", "--manager", "A")
        view = json.loads(cli("show", "A"))
        self.assertTrue(view["can_manage_graph"])
        self.assertEqual(len(view["peers"]), 2)
        cli("set", "A", "custom", "--edge", "B", "C", "--edge", "C", "D")
        self.assertEqual(json.loads(cli("show", "B"))["peers"][0]["label"], "C")
        self.assertEqual(json.loads(cli("show", "A"))["peers"], [])

    @unittest.skipUnless(shutil.which("node"), "requires Node.js for the native adapters")
    def test_strict_native_adapters(self):
        host = self.harness.sessions
        host.board.operator(self.auth["A"]["session_id"], 1, "open")
        self.native_graph_exchange()

    @unittest.skipUnless(shutil.which("node"), "requires Node.js for the native adapters")
    def test_cross_harness_native_adapters(self):
        self.native_graph_exchange()

    def native_graph_exchange(self):
        agent = SessionAgent(self.clients["A"], Model(), self.skill)
        [task] = agent.request_peer("B", "先独立核对，再汇总")["tasks"]
        self.run_adapters("graph", self.auth, self.clients["A"], task)

    @unittest.skipUnless(shutil.which("node"), "requires Node.js for the native adapters")
    def test_tree_cross_harness_native_adapters(self):
        host = self.harness.sessions
        auth = {key: host.register(key) for key in "ABC"}
        host.create_tree(auth["A"]["token"], [auth[k]["token"] for k in "BC"], "chain")
        client = SessionClient(self.port, auth["A"]["token"])
        task = client.request("/delegate", {"child_id": auth["B"]["session_id"], "instruction": "先独立核对，再汇总"})
        self.run_adapters("tree", auth, client, task)

    def run_adapters(self, topology, auth, client, task):
        for key, backend, native_id in (("B", "deepseek-harness", "native-dsh"), ("C", "opencode", "ses_graph_test")):
            self.harness.sessions.configure_runtime(auth[key]["token"], backend, "fixture", True,
                                                    conversation={"session_id": native_id})
        path = self.scratch / "state.json"
        origin = client._origin
        path.write_text(json.dumps({"tree": {**auth["C"], "base_url": origin},
                                    "opencode": {"session_id": "ses_graph_test"}}), encoding="utf-8")
        run = subprocess.run(["node", str(Path(__file__).with_name("graph_adapters.mjs"))],
                             input=json.dumps({"topology": topology, "stateFile": str(path), "origin": origin, "dshToken": auth["B"]["token"]}),
                             capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        result = client.request("/task-status", {"task_id": task["task_id"], "acknowledge": True})
        self.assertEqual(result["result"]["output"], "核对完成，三乘七等于二十一")
