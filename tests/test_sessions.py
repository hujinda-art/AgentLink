import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from threading import Event, Thread
from urllib.request import Request, urlopen
from unittest.mock import patch

from agent_harness.core import Harness, Store
from agent_harness.model import Model, ModelError
from agent_harness.server import make_handler
from agent_harness.sessions import DispatchRequestConflict, SessionConflict, SessionExchange
from agent_sessions import SESSION_SKILL_PATH
from agent_sessions.client import SessionAgent, SessionClient, SessionRequestError, _tool
from agent_sessions.runtime import SessionRuntime
from agent_tree.skills import NodeSkill


REVIEW_PROFILE = {
    "role": "审核员", "capabilities": ["核对输出约束"], "traits": ["逐项检查"],
    "deliverables": ["检查清单"], "limitations": ["不查询外部资料"],
}


class SessionExchangeTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.store = Store(Path(scratch.name) / "test.db")
        self.now = 100
        self.exchange = SessionExchange(
            self.store.connect, stage_timeout=3, queue_timeout=10, clock=lambda: self.now
        )
        self.parent = self.exchange.register("A")
        self.child = self.exchange.register("B")
        self.a = self.parent["token"]
        self.b = self.child["token"]
        self.exchange.change_binding(self.a, self.b, bind=True)

    def delegate(self, instruction):
        return self.exchange.delegate(self.a, self.child["session_id"], instruction)["task_id"]

    def test_background_dispatch_and_resume_on_first_result(self):
        task = self.delegate("parent work")
        claim = self.exchange.claim(self.b)
        upstream = {key: claim[key] for key in ("task_id", "attempt", "stage")}
        children = [self.exchange.register(name) for name in ("first", "second")]
        for child in children:
            self.exchange.change_binding(self.b, child["token"], bind=True)
        delegated = self.exchange.delegate_many(self.b, [{"child_id": child["session_id"], "instruction": "part"}
                                                         for child in children], upstream=upstream, background=True)
        self.assertEqual(self.exchange.task_status(self.a, task)["status"], "running")
        first, second = (self.exchange.claim(child["token"]) for child in children)
        self.assertEqual(self.exchange.read_task_updates(self.b, task)["updates"], [])
        self.assertEqual(self.exchange.wait_task_updates(self.b, upstream, progress="local work done")["status"],
                         "waiting_subtask")
        self.exchange.result(children[1]["token"], second["task_id"], 1, "completed", "second arrived first")
        resumed = self.exchange.claim(self.b)
        self.assertEqual((resumed["task_id"], resumed["stage"]), (task, 2))
        self.assertEqual(resumed["update_checkpoint"], "local work done")
        self.assertEqual([event["task_id"] for event in resumed["task_updates"]["updates"]], [second["task_id"]])
        self.assertEqual(self.exchange.batch_status(self.b, delegated["batch_id"])["status"], "pending")
        self.exchange.result(children[0]["token"], first["task_id"], 1, "completed", "first arrived second")
        current = {key: resumed[key] for key in ("task_id", "attempt", "stage")}
        update = self.exchange.wait_task_updates(self.b, current, resumed["task_updates"]["next_after"])
        self.assertEqual(update["status"], "updates_available")
        self.assertEqual([event["content"]["output"] for event in update["updates"]], ["first arrived second"])

    def test_bidirectional_messages_queue_while_busy_and_coalesce_resume(self):
        task = self.delegate("work")
        claim = self.exchange.claim(self.b)
        upstream = {key: claim[key] for key in ("task_id", "attempt", "stage")}
        self.exchange.send_task_message(self.a, task, "note", "new attachment")
        self.assertEqual(self.exchange.task_status(self.a, task)["status"], "running")
        self.exchange.send_task_message(self.b, task, "question", "which version?")
        self.assertEqual(self.exchange.read_task_updates(self.a, task)["updates"][0]["content"]["text"], "which version?")
        incoming = self.exchange.read_task_updates(self.b, task)
        self.assertEqual(incoming["updates"][0]["content"]["text"], "new attachment")
        stranger = self.exchange.register("stranger")
        with self.assertRaises(PermissionError):
            self.exchange.send_task_message(stranger["token"], task, "note", "unauthorized")
        self.assertEqual(self.exchange.wait_task_updates(self.b, upstream, incoming["next_after"])["status"], "waiting_subtask")
        self.exchange.send_task_message(self.a, task, "answer", "newest")
        self.exchange.send_task_message(self.a, task, "note", "use section one")
        resumed = self.exchange.claim(self.b)
        self.assertEqual(resumed["stage"], 2)
        self.assertEqual([item["content"]["text"] for item in resumed["task_updates"]["updates"]], ["newest", "use section one"])
        self.assertIsNone(self.exchange.claim(self.b))

    def test_dispatch_stage_override_is_preserved_and_capped_by_upstream(self):
        child = self.child["session_id"]
        long = self.exchange.delegate(self.a, child, "long", request_id="budget", stage_timeout_seconds=20,
                                      task_timeout_seconds=900)
        self.assertEqual(self.exchange.delegate(self.a, child, "long", request_id="budget",
                                                stage_timeout_seconds=20, task_timeout_seconds=900), long)
        with self.assertRaises(DispatchRequestConflict):
            self.exchange.delegate(self.a, child, "long", request_id="budget", stage_timeout_seconds=21)
        self.now = 105
        task = self.exchange.claim(self.b)
        self.assertEqual(task["stage_remaining_seconds"], 20)
        self.assertEqual(task["deadline"], 125)
        self.assertEqual(task["overall_deadline_at"], 1000)
        grandchild = self.exchange.register("C")
        self.exchange.change_binding(self.b, grandchild["token"], bind=True)
        upstream = {key: task[key] for key in ("task_id", "attempt", "stage")}
        self.exchange.delegate(self.b, grandchild["session_id"], "nested", upstream=upstream,
                               stage_timeout_seconds=1200, task_timeout_seconds=1200)
        nested = self.exchange.claim(grandchild["token"])
        self.assertEqual(nested["deadline"], task["overall_deadline_at"])

    def test_dispatch_stage_override_is_validated_per_batch_item(self):
        second = self.exchange.register("C")
        self.exchange.change_binding(self.a, second["token"], bind=True)
        tasks = [{"child_id": self.child["session_id"], "instruction": "quick"},
                 {"child_id": second["session_id"], "instruction": "slow", "stage_timeout_seconds": 30}]
        self.exchange.delegate_many(self.a, tasks)
        self.assertEqual(self.exchange.claim(self.b)["stage_remaining_seconds"], 3)
        self.assertEqual(self.exchange.claim(second["token"])["stage_remaining_seconds"], 30)

    def test_extension_waits_past_original_stage_then_resumes_with_progress(self):
        task = self.delegate("read a large document")
        self.exchange.claim(self.b)
        self.now = 102
        args = (self.b, task, 1, 1, 20, "need more time", "parsed first section")
        self.exchange.request_extension(*args)
        self.assertEqual(self.exchange.request_extension(*args)["status"], "extension_requested")
        self.now = 105
        request = self.exchange.task_status(self.a, task)
        self.assertEqual(request["result"]["requested_seconds"], 20)
        self.assertIsNone(self.exchange.claim(self.b))
        with self.assertRaises(PermissionError):
            self.exchange.decide_extension(self.b, task, request["result_seq"], 15)
        with self.assertRaises(SessionConflict):
            self.exchange.decide_extension(self.a, task, request["result_seq"] + 1, 15)
        self.exchange.decide_extension(self.a, task, request["result_seq"], 15, total_extension_seconds=30)
        claim = self.exchange.claim(self.b)
        self.assertEqual((claim["task_id"], claim["attempt"], claim["stage"]), (task, 1, 2))
        self.assertEqual((claim["deadline"], claim["overall_deadline_at"]), (120, 730))
        self.assertEqual(claim["extension"]["progress"], "parsed first section")
        self.exchange.result(self.b, task, 1, "completed", "answer", stage=2)
        self.assertEqual(self.exchange.task_status(self.a, task)["status"], "completed")

    def test_extension_denial_ends_task_and_expired_stage_cannot_request(self):
        task = self.delegate("test")
        self.exchange.claim(self.b)
        self.exchange.request_extension(self.b, task, 1, 1, 20, "need more time", "partial work")
        seq = self.exchange.task_status(self.a, task)["result_seq"]
        self.assertEqual(self.exchange.decide_extension(self.a, task, seq, 0)["status"], "extension_denied")
        self.assertEqual(self.exchange.task_status(self.a, task)["result"]["progress"], "partial work")
        next_task = self.delegate("another task")
        self.now = self.exchange.claim(self.b)["hard_deadline_at"]
        with self.assertRaises(SessionConflict):
            self.exchange.request_extension(self.b, next_task, 1, 1, 20, "too late")

    def test_claim_is_atomic_and_unbind_keeps_accepted_task_route(self):
        active = self.delegate("active")
        queued = self.delegate("queued")
        with ThreadPoolExecutor(max_workers=2) as executor:
            claimed = list(executor.map(self.exchange.claim, (self.b, self.b)))
        [task] = [item for item in claimed if item is not None]
        active, queued = (
            (active, queued) if task["task_id"] == active else (queued, active)
        )
        self.exchange.change_binding(self.a, self.b, bind=False)
        self.assertIsNone(self.exchange.claim(self.b))
        with self.assertRaises(PermissionError):
            self.delegate("new")
        self.exchange.result(self.b, active, task["attempt"], "completed", "answer")
        events = self.exchange.snapshot(self.a)["events"]
        self.assertIn((queued, "cancelled"), {(row["task_id"], row["event"]) for row in events})
        self.assertEqual(events[-1]["task_id"], active)
        self.assertEqual(events[-1]["content"], {"output": "answer"})

    def test_rejects_cycles_and_separates_queue_timeout_from_execution_timeout(self):
        with self.assertRaisesRegex(SessionConflict, "环"):
            self.exchange.change_binding(self.b, self.a, bind=True)
        third = self.exchange.register("C")
        with self.assertRaisesRegex(SessionConflict, "已有"):
            self.exchange.change_binding(third["token"], self.b, bind=True)
        waiting = self.delegate("wait")
        self.now += 10
        self.assertIsNone(self.exchange.claim(self.b))
        running = self.delegate("run")
        task = self.exchange.claim(self.b)
        self.now += 3
        self.assertEqual(self.exchange.task_status(self.a, running)["status"], "overdue")
        self.now = task["hard_deadline_at"]
        late = self.exchange.result(self.b, running, task["attempt"], "completed", "late")
        self.assertEqual(late["status"], "overall_timeout")
        events = self.exchange.snapshot(self.a)["events"]
        self.assertIn((waiting, "queue_timeout"), {(row["task_id"], row["event"]) for row in events})
        self.assertEqual(events[-1]["event"], "overall_timeout")
        self.assertIsNone(events[-1]["content"])

    def test_clarification_can_resume_once_and_rejects_an_old_attempt(self):
        task_id = self.delegate("Investigate")
        self.exchange.claim(self.b)
        self.exchange.result(self.b, task_id, 1, "needs_clarification", "Which year?")
        self.exchange.change_binding(self.a, self.b, bind=False)
        self.exchange.clarify(self.a, task_id, "2024")
        task = self.exchange.claim(self.b)
        self.assertEqual((task["attempt"], task["clarification"]), (2, "2024"))
        with self.assertRaises(SessionConflict):
            self.exchange.result(self.b, task_id, 1, "completed", "stale answer")
        reply = self.exchange.result(self.b, task_id, 2, "needs_clarification", "Which month?")
        self.assertEqual(reply["status"], "clarification_limit")

    def test_dsh_writer_wait_preserves_attempt_and_stage_budget(self):
        first = self.delegate("run after release")
        self.exchange.note_waiting_for_dsh(self.a)
        self.assertNotIn("wait_reason", self.exchange.task_status(self.a, first))
        self.exchange.note_waiting_for_dsh(self.b)
        queued = self.exchange.task_status(self.a, first)
        self.assertEqual((queued["status"], queued["attempt"], queued["wait_reason"]),
                         ("queued", 0, "dsh_session_busy"))

        self.now += 8
        claimed = self.exchange.claim(self.b)
        self.assertEqual((claimed["task_id"], claimed["attempt"], claimed["stage_remaining_seconds"]), (first, 1, 3))
        self.assertNotIn("wait_reason", self.exchange.task_status(self.a, first))
        self.exchange.result(self.b, first, 1, "completed", "finished")

        expired = self.delegate("writer never released")
        self.exchange.note_waiting_for_dsh(self.b)
        self.now += 10
        self.assertIsNone(self.exchange.claim(self.b))
        timed_out = self.exchange.task_status(self.a, expired)
        self.assertEqual((timed_out["status"], timed_out["attempt"], timed_out["wait_reason"]),
                         ("queue_timeout", 0, "dsh_session_busy"))

    def test_dsh_desktop_only_peeks_at_its_registered_native_session(self):
        self.exchange.configure_runtime(self.b, "deepseek-harness", "", True,
                                        conversation={"session_id": "original-dsh-session"})
        task = self.delegate("execute in the desktop window")
        for token, native in ((self.a, "original-dsh-session"), (self.b, "other-session")):
            with self.assertRaises(PermissionError):
                self.exchange.dsh_desktop_pending(token, native)
        expected = {"task_id": task, "attempt": 1, "stage": 1}
        self.assertEqual(self.exchange.dsh_desktop_pending(self.b, "original-dsh-session"), {"expected": expected})
        self.assertEqual(self.exchange.task_status(self.a, task)["attempt"], 0)
        self.exchange.claim(self.b, expected=expected)
        self.assertEqual(self.exchange.dsh_desktop_pending(self.b, "original-dsh-session"), {"expected": None})

    def test_generic_pending_checks_token_and_native_session_without_dsh_type(self):
        self.exchange.configure_runtime(self.b, "opencode", "opencode-go/deepseek-v4.1-flash", True,
                                        conversation={"session_id": "ses-original"})
        task = self.delegate("run in the OpenCode window")
        for token, native in ((self.a, "ses-original"), (self.b, "ses-other")):
            with self.assertRaises(PermissionError):
                self.exchange.session_pending(token, native)
        expected = {"task_id": task, "attempt": 1, "stage": 1}
        self.assertEqual(self.exchange.session_pending(self.b, "ses-original"), {"expected": expected})
        self.assertEqual(self.exchange.task_status(self.a, task)["attempt"], 0)
        claimed = self.exchange.claim(self.b, expected=expected)
        self.assertEqual(claimed["task_id"], task)
        self.assertEqual(self.exchange.session_pending(self.b, "ses-original"), {"expected": None})

    def test_explicit_interrupt_preserves_binding_and_original_input(self):
        task_id = self.delegate("private instruction")
        restarted = SessionExchange(self.store.connect, stage_timeout=3)
        restarted.interrupt_unfinished()
        state = restarted.snapshot(self.b)
        self.assertEqual(state["parent_id"], self.parent["session_id"])
        self.assertIsNone(restarted.claim(self.b))
        events = [row for row in state["events"] if row["task_id"] == task_id]
        self.assertEqual([row["event"] for row in events], ["dispatched", "interrupted"])
        self.assertEqual(events[0]["content"]["instruction"], "private instruction")

    def test_completed_payloads_from_previous_host_require_ack(self):
        task_id = self.delegate("completed during the old host run")
        self.exchange.claim(self.b)
        self.exchange.result(self.b, task_id, 1, "completed", "old payload")
        restarted = SessionExchange(self.store.connect, stage_timeout=3, inbox_capacity=1)
        self.assertEqual(restarted.inbox_flow(self.a)["signal"], "busy")
        status = restarted.task_status(self.a, task_id)
        self.assertEqual(status["status"], "completed")
        self.assertEqual(status["result"], {"output": "old payload"})
        restarted.task_status(self.a, task_id, acknowledge=True)
        self.assertEqual(restarted.inbox_flow(self.a)["signal"], "ready")

    def test_payload_retention_reclaims_only_consumed_results(self):
        self.exchange = SessionExchange(self.store.connect, stage_timeout=3, inbox_capacity=1,
                                        clock=lambda: self.now, consumed_payload_ttl=2, unread_payload_ttl=10)
        self.exchange.inbox_flow(self.a)
        task = self.delegate("input")
        self.exchange.claim(self.b)
        self.exchange.result(self.b, task, 1, "completed", "first result")
        self.assertEqual(self.exchange.task_status(self.a, task, acknowledge=True)["result"], {"output": "first result"})
        self.exchange.prune_payloads()
        self.now += 2
        self.exchange.prune_payloads()
        first = self.exchange.task_status(self.a, task)
        self.assertEqual((first["status"], first["result"]), ("completed", None))
        unread = self.delegate("second input")
        self.exchange.claim(self.b)
        self.exchange.result(self.b, unread, 1, "completed", "unread result")
        self.assertEqual(self.exchange.inbox_flow(self.a)["signal"], "busy")
        self.now += 10
        self.exchange.prune_payloads()
        self.assertEqual(self.exchange.inbox_flow(self.a)["signal"], "busy")
        self.assertEqual(self.exchange.task_status(self.a, unread, acknowledge=True)["result"],
                         {"output": "unread result"})
        abandoned = self.delegate("left queued after clients exit")
        self.now += 301
        self.exchange.prune_payloads()
        self.assertEqual(self.exchange.task_status(self.a, abandoned)["status"], "queue_timeout")
        abandoned_events = [event for event in self.exchange.snapshot(self.a)["events"]
                            if event["task_id"] == abandoned]
        self.assertTrue(all(event["content"] is None for event in abandoned_events))

    def test_pruning_preserves_queued_input_and_nested_result_until_parent_finishes(self):
        self.exchange = SessionExchange(self.store.connect, stage_timeout=20,
                                        clock=lambda: self.now, consumed_payload_ttl=2, unread_payload_ttl=4)
        c = self.exchange.register("C")
        self.exchange.change_binding(self.b, c["token"], bind=True)
        original = self.delegate("synthesize")
        self.now += 4
        self.exchange.prune_payloads()
        parent = self.exchange.claim(self.b)
        self.assertEqual(parent["instruction"], "synthesize")
        self.exchange.delegate(self.b, c["session_id"], "nested",
                               upstream={key: parent[key] for key in ("task_id", "attempt", "stage")})
        task = self.exchange.claim(c["token"])
        self.exchange.result(c["token"], task["task_id"], 1, "completed", "nested finding")
        self.exchange.task_status(self.b, task["task_id"], acknowledge=True)
        self.now += 4
        self.exchange.prune_payloads()
        self.now += 4
        self.exchange.prune_payloads()
        resumed = self.exchange.claim(self.b)
        self.assertEqual(resumed["subtask_results"][0]["content"], {"output": "nested finding"})
        self.exchange.result(self.b, original, 1, "completed", "summary", stage=resumed["stage"])
        self.now += 2
        self.exchange.prune_payloads()
        self.assertIsNone(self.exchange.task_status(self.b, task["task_id"])["result"])

    def test_acknowledged_batch_results_survive_until_after_batch_finishes(self):
        self.exchange = SessionExchange(self.store.connect, stage_timeout=90, inbox_capacity=1,
                                        clock=lambda: self.now, consumed_payload_ttl=2,
                                        unread_payload_ttl=4, batch_result_ttl=8)
        c = self.exchange.register("C")
        self.exchange.change_binding(self.a, c["token"], bind=True)
        self.exchange.inbox_flow(self.a)
        batch = self.exchange.delegate_many(self.a, [
            {"child_id": child["session_id"], "instruction": "check"} for child in (self.child, c)
        ])
        first = self.exchange.claim(self.b)
        self.exchange.result(self.b, first["task_id"], 1, "completed", "fast result")
        self.assertIsNone(self.exchange.claim(c["token"]))
        early = self.exchange.batch_status(self.a, batch["batch_id"], acknowledge=True)
        self.assertEqual(early["status"], "pending")
        second = self.exchange.claim(c["token"])
        self.exchange.prune_payloads()
        self.now += 20
        self.exchange.prune_payloads()
        self.exchange.result(c["token"], second["task_id"], 1, "completed", "slow result")
        self.exchange.batch_status(self.a, batch["batch_id"], acknowledge=True)
        self.now += 2
        self.exchange.prune_payloads()
        finished = self.exchange.batch_status(self.a, batch["batch_id"])
        self.assertEqual(finished["status"], "finished")
        self.assertEqual([task["result"] for task in finished["tasks"]],
                         [{"output": "fast result"}, {"output": "slow result"}])
        self.now += 8
        self.exchange.prune_payloads()
        self.assertTrue(all(task["result"] is None
                            for task in self.exchange.batch_status(self.a, batch["batch_id"])["tasks"]))

    def test_overall_deadline_is_inherited_and_caps_resumed_and_waiting_stages(self):
        self.exchange = SessionExchange(self.store.connect, stage_timeout=6, queue_timeout=30,
                                        clock=lambda: self.now, task_timeout=12)
        c = self.exchange.register("C")
        self.exchange.change_binding(self.b, c["token"], bind=True)
        task = self.delegate("research and summarize")
        self.now += 3
        first = self.exchange.claim(self.b)
        self.assertEqual((first["remaining_seconds"], first["stage_remaining_seconds"]), (9, 6))
        self.now += 2
        upstream = {key: first[key] for key in ("task_id", "attempt", "stage")}
        self.exchange.delegate(self.b, c["session_id"], "first check", upstream=upstream)
        self.now += 3
        completed = self.exchange.claim(c["token"])
        self.assertEqual((completed["overall_deadline_at"], completed["remaining_seconds"]), (112, 4))
        self.exchange.result(c["token"], completed["task_id"], 1, "completed", "evidence")
        resumed = self.exchange.claim(self.b)
        self.assertEqual((resumed["stage"], resumed["remaining_seconds"], resumed["stage_remaining_seconds"]), (2, 4, 4))
        self.assertEqual(resumed["subtask_results"][0]["content"], {"output": "evidence"})
        upstream["stage"] = resumed["stage"]
        second = self.exchange.delegate(self.b, c["session_id"], "second check", upstream=upstream)
        self.now = 112
        self.exchange.prune_payloads()
        self.assertIsNone(self.exchange.claim(c["token"]))
        self.assertEqual(self.exchange.task_status(self.a, task)["alert"], "budget_exhausted")
        final = self.exchange.claim(self.b)
        self.assertEqual(final["remaining_seconds"], 0)
        self.assertEqual(final["hard_remaining_seconds"], 120)
        self.now += 120
        self.assertEqual(self.exchange.task_status(self.a, task)["status"], "overall_timeout")
        self.assertEqual(self.exchange.task_status(self.b, second["task_id"])["status"], "overall_timeout")
        self.assertEqual(self.exchange.task_status(self.b, completed["task_id"])["result"], {"output": "evidence"})
        self.assertEqual(self.exchange.result(self.b, task, 1, "completed", "late", stage=final["stage"])["status"],
                         "overall_timeout")

    def test_dispatch_key_replays_after_restart_and_changes_in_binding(self):
        child_id = self.child["session_id"]
        payload = {"child_id": child_id, "instruction": "check", "request_id": "dispatch-1"}

        class LostResponseClient(SessionClient):
            attempts = 0

            def request(client, endpoint, data=None, **kwargs):
                client.attempts += 1
                response = self.exchange.delegate(self.a, **data)
                if client.attempts == 1:
                    raise TimeoutError("response lost after commit")
                return response

        client = LostResponseClient()
        reply = client.dispatch("/delegate", payload)
        self.assertEqual(client.attempts, 2)
        self.assertEqual(len([event for event in self.exchange.snapshot(self.a)["events"]
                              if event["event"] == "dispatched"]), 1)
        self.exchange.change_binding(self.a, self.b, bind=False)
        restarted = SessionExchange(self.store.connect, stage_timeout=3, clock=lambda: self.now)
        self.assertEqual(restarted.delegate(self.a, **payload), reply)
        with self.assertRaisesRegex(DispatchRequestConflict, "request_id"):
            restarted.delegate(self.a, child_id, "different", request_id="dispatch-1")
        restarted.change_binding(self.a, self.b, bind=True)
        second = restarted.delegate(self.a, child_id, "check", request_id="dispatch-2")
        self.assertNotEqual(second["task_id"], reply["task_id"])

    def test_clarification_retry_does_not_ack_early_or_block_later_results(self):
        c = self.exchange.register("C")
        d = self.exchange.register("D")
        self.exchange.change_binding(self.a, c["token"], bind=True)
        self.exchange.change_binding(self.a, d["token"], bind=True)
        self.exchange.inbox_flow(self.a)
        tasks = []
        for worker, state, content in ((self.child, "needs_clarification", "Which year?"),
                                       (c, "needs_clarification", "Which month?"),
                                       (d, "completed", "independent result")):
            task = self.exchange.delegate(self.a, worker["session_id"], content)["task_id"]
            self.exchange.claim(worker["token"])
            self.exchange.result(worker["token"], task, 1, state, content)
            tasks.append(task)
        retry_once, retry_exhausted, completed = tasks
        initial = self.exchange.snapshot(self.a)
        events = {row["task_id"]: row["seq"] for row in initial["events"]
                  if row["event"] in ("needs_clarification", "completed")}
        clock = [0]
        timeline = []
        attempts = {retry_once: 0, retry_exhausted: 0}

        class Agent:
            def __init__(agent):
                agent.client = agent

            def request(agent, endpoint, data):
                if endpoint == "/flow":
                    timeline.append(("ack", data))
                    return self.exchange.inbox_flow(self.a, **data)
                self.assertEqual(endpoint, "/task-status")
                return self.exchange.task_status(self.a, data["task_id"])

            def resume(agent, event, _):
                task = event["task_id"]
                if event["event"] == "completed":
                    timeline.append(("resume", task))
                if event["event"] != "needs_clarification":
                    return None
                attempts[task] += 1
                timeline.append(("attempt", task, attempts[task]))
                if task == retry_exhausted or attempts[task] == 1:
                    raise ModelError("temporary model failure")
                self.exchange.clarify(self.a, task, "2026", event_seq=event["seq"])

            def step(agent, **_):
                clock[0] += 2
                if clock[0] == 6:
                    runtime._stop.set()
                return {"task": None}

        class Inbox:
            cursor = 0

            def get(inbox, **_):
                snapshot = self.exchange.snapshot(self.a, inbox.cursor)
                inbox.cursor = snapshot["next_cursor"]
                return snapshot

        messages = []
        runtime = SessionRuntime(Agent(), messages.append, interval=0.5)
        runtime._received = Inbox()
        with patch("agent_sessions.runtime.monotonic", side_effect=lambda: clock[0]):
            runtime._run()

        self.assertEqual(attempts, {retry_once: 2, retry_exhausted: 3})
        self.assertLess(timeline.index(("ack", {"event_seq": events[completed]})),
                        timeline.index(("attempt", retry_once, 2)))
        self.assertLess(timeline.index(("attempt", retry_once, 2)),
                        timeline.index(("ack", {"event_seq": events[retry_once]})))
        self.assertLess(timeline.index(("attempt", retry_exhausted, 3)),
                        timeline.index(("ack", {"event_seq": events[retry_exhausted]})))
        self.assertIn("Which month?", [message.get("question") for message in messages if isinstance(message, dict)])
        self.assertEqual(self.exchange.task_status(self.a, retry_once)["status"], "queued")

    def test_worker_leases_and_mounted_capabilities_are_separate_from_profile_claims(self):
        self.exchange.configure_runtime(self.b, "demo", None, True, [{"name": "实验库", "scope": "实验专用"}])
        self.exchange.publish_profile(self.b, {**REVIEW_PROFILE, "capabilities": ["自述可访问生产库"]})
        first = self.exchange.snapshot(self.a)["children"][0]
        self.assertEqual(first["presence"]["status"], "unknown")
        self.assertEqual(first["host_capabilities"]["knowledge_bases"], [{"name": "实验库", "scope": "实验专用"}])
        self.assertIn("lookup_knowledge", first["host_capabilities"]["tools"])
        self.assertEqual(first["host_capabilities"]["source"], "host_runtime")
        self.assertEqual(first["profile"]["capabilities"], ["自述可访问生产库"])
        self.exchange.worker_presence(self.b, "first", True)
        self.exchange.worker_presence(self.b, "second", True)
        self.exchange.worker_presence(self.b, "first", False)
        self.assertEqual(self.exchange.catalog(self.a)["sessions"][0]["presence"]["status"], "online")
        self.now += 30
        with self.assertRaisesRegex(SessionConflict, "离线"):
            self.delegate("do not queue for a disconnected worker")
        self.assertEqual(self.exchange.snapshot(self.a)["children"][0]["presence"]["status"], "offline")
        self.exchange.worker_presence(self.b, "second", True)
        task_id = self.delegate("worker is back")
        self.assertEqual(self.exchange.claim(self.b)["task_id"], task_id)

    def test_profile_is_optional_and_private_profile_still_reaches_its_bound_parent(self):
        outsider = self.exchange.register("C")
        self.exchange.configure_runtime(self.b, "openai_compatible", "configured-model", None)
        [pending] = self.exchange.catalog(outsider["token"])["sessions"]
        self.assertIsNone(pending["profile"])
        self.assertEqual(pending["runtime"]["model_name"], "configured-model")
        with self.assertRaises(ValueError):
            self.exchange.publish_profile(self.b, {**REVIEW_PROFILE, "model_name": "spoof"})
        self.exchange.publish_profile(self.b, REVIEW_PROFILE)
        self.exchange.configure_runtime(self.b, "openai_compatible", "configured-model", False)
        self.exchange.configure_runtime(self.b, "openai_compatible", "updated-model", None)
        restarted = SessionExchange(self.store.connect, stage_timeout=3)
        self.assertEqual(restarted.catalog(outsider["token"])["sessions"], [])
        [child] = restarted.snapshot(self.a)["children"]
        self.assertEqual(child["profile"]["role"], "审核员")
        self.assertEqual(child["profile"]["source"], "agent_declared")
        self.assertEqual(child["runtime"], {
            "backend": "openai_compatible", "model_name": "updated-model", "source": "client_configured",
        })
        self.assertNotIn("token", child)

    def test_full_inbox_blocks_claims_and_stops_delivery_after_its_own_deadline(self):
        self.exchange = SessionExchange(self.store.connect, stage_timeout=3, queue_timeout=10,
                                        inbox_capacity=1, clock=lambda: self.now)
        c = self.exchange.register("C")
        self.exchange.change_binding(self.a, c["token"], bind=True)
        self.exchange.inbox_flow(self.a)
        first = self.delegate("first")
        overflow = self.exchange.delegate(self.a, c["session_id"], "overflow")["task_id"]
        self.exchange.claim(self.b)
        self.exchange.claim(c["token"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda item: self.exchange.result(*item), [
                (self.b, first, 1, "completed", "one"),
                (c["token"], overflow, 1, "completed", "two"),
            ]))
        self.assertEqual({item["status"] for item in replies}, {"buffered", "completed"})
        [accepted] = [event for event in self.exchange.snapshot(self.a)["events"]
                      if event["event"] == "completed"]
        withheld = next(item for item in replies if item["status"] == "buffered")["task_id"]
        owner = self.b if withheld == first else c["token"]
        self.assertEqual(self.exchange.inbox_flow(self.a)["signal"], "busy")
        self.assertEqual(self.exchange.snapshot(owner)["parent_signal"], "busy")
        self.delegate("sits in the queue while the parent is full")
        self.assertIsNone(self.exchange.claim(self.b))
        with self.assertRaisesRegex(ValueError, "其他会话"):
            self.exchange.inbox_flow(owner, accepted["seq"])
        self.now += 4
        self.assertEqual(self.exchange.result_slot(owner, withheld, 1)["status"], "buffered")
        self.now += 6
        self.assertEqual(self.exchange.result_slot(owner, withheld, 1)["status"], "delivery_timeout")
        self.assertEqual(self.exchange.inbox_flow(self.a, accepted["seq"])["signal"], "ready")
        self.assertTrue(any(event["event"] == "delivery_timeout" and event["task_id"] == withheld
                            for event in self.exchange.snapshot(self.a)["events"]))

    def test_subtask_resumes_original_attempt_and_rejects_old_stage(self):
        c = self.exchange.register("C")
        self.exchange.change_binding(self.b, c["token"], bind=True)
        original = self.delegate("assemble an answer")
        running = self.exchange.claim(self.b)
        upstream = {key: running[key] for key in ("task_id", "attempt", "stage")}
        with self.assertRaises(PermissionError):
            self.exchange.delegate(self.a, self.child["session_id"], "forged", upstream=upstream)
        nested = self.exchange.delegate(self.b, c["session_id"], "check input", upstream=upstream)["task_id"]
        self.now += 4
        unrelated = self.delegate("other work while C is pending")
        self.assertEqual(self.exchange.claim(self.b)["task_id"], unrelated)
        self.exchange.result(self.b, unrelated, 1, "completed", "unrelated", stage=1)
        self.assertIsNone(self.exchange.claim(self.b))

        self.assertEqual(self.exchange.claim(c["token"])["task_id"], nested)
        self.exchange.result(c["token"], nested, 1, "needs_clarification", "Which year?")
        resumed = self.exchange.claim(self.b)
        self.assertEqual((resumed["task_id"], resumed["attempt"], resumed["stage"]), (original, 1, 2))
        self.assertEqual(resumed["subtask_results"][0]["content"], {"question": "Which year?"})
        with self.assertRaises(SessionConflict):
            self.exchange.result(self.b, original, 1, "completed", "stale stage", stage=1)
        upstream["stage"] = 2
        self.exchange.clarify(self.b, nested, "2026", upstream=upstream)
        self.assertIsNone(self.exchange.claim(self.b))
        retry = self.exchange.claim(c["token"])
        self.assertEqual((retry["attempt"], retry["clarification"]), (2, "2026"))
        self.exchange.result(c["token"], nested, 2, "completed", "answer from C")
        resumed = self.exchange.claim(self.b)
        self.assertEqual((resumed["task_id"], resumed["attempt"], resumed["stage"]), (original, 1, 3))
        self.assertEqual(resumed["subtask_results"][0]["content"], {"output": "answer from C"})
        self.exchange.result(self.b, original, 1, "completed", "B's synthesis", stage=3)
        a_events = self.exchange.snapshot(self.a)["events"]
        self.assertEqual(a_events[-1]["content"], {"output": "B's synthesis"})
        self.assertNotIn(nested, {event["task_id"] for event in a_events})
        nested_events = [e for e in self.exchange.snapshot(self.b)["events"] if e["task_id"] == nested]
        self.assertTrue(all(event["upstream_id"] == original for event in nested_events))

    def test_cancelled_subtask_releases_the_waiting_parent(self):
        c = self.exchange.register("C")
        self.exchange.change_binding(self.b, c["token"], bind=True)
        original = self.delegate("assemble")
        running = self.exchange.claim(self.b)
        self.exchange.delegate(self.b, c["session_id"], "unfinished",
                               upstream={key: running[key] for key in ("task_id", "attempt", "stage")})
        self.exchange.change_binding(self.b, c["token"], bind=False)
        resumed = self.exchange.claim(self.b)
        self.assertEqual(resumed["task_id"], original)
        self.assertEqual(resumed["subtask_results"][0]["status"], "cancelled")

    def test_managed_tree_changes_are_root_only_atomic_and_keep_running_results(self):
        third = self.exchange.register("C")
        c, c_id = third["token"], third["session_id"]
        a_id, b_id = self.parent["session_id"], self.child["session_id"]
        self.exchange.change_binding(self.a, c, bind=True)
        old_task = self.exchange.delegate(self.a, c_id, "already running")["task_id"]
        self.assertEqual(self.exchange.claim(c)["task_id"], old_task)
        queued = self.exchange.delegate(self.a, c_id, "not claimed")["task_id"]
        star = self.exchange.create_tree(self.a, [self.b, c], "star")
        self.assertEqual(star, self.exchange.tree(self.b))
        self.assertTrue(self.exchange.snapshot(self.a)["can_manage_tree"])
        self.assertFalse(self.exchange.snapshot(self.b)["can_manage_tree"])
        with self.assertRaises(PermissionError):
            self.exchange.configure_tree(self.b, "chain", [a_id, b_id, c_id], [], star["revision"])
        with self.assertRaises(SessionConflict):
            self.exchange.change_binding(self.b, c, bind=True)
        with self.assertRaises(ValueError):
            self.exchange.configure_tree(self.a, "custom", [], [
                {"parent_id": c_id, "child_id": b_id}, {"parent_id": b_id, "child_id": c_id},
            ], star["revision"])
        self.assertEqual(self.exchange.tree(self.a), star)
        chain = self.exchange.configure_tree(self.a, "chain", [a_id, b_id, c_id], [], star["revision"])
        self.assertEqual(chain["links"][-1], {"parent_id": b_id, "child_id": c_id})
        with self.assertRaises(SessionConflict):
            self.exchange.move_tree_node(self.a, c_id, a_id, star["revision"])
        self.assertEqual(self.exchange.tree(c), chain)
        self.exchange.result(c, old_task, 1, "completed", "still for A")
        events = self.exchange.snapshot(self.a)["events"]
        self.assertIn((queued, "cancelled"), {(event["task_id"], event["event"]) for event in events})
        self.assertEqual(events[-1]["content"], {"output": "still for A"})
        self.assertEqual(self.exchange.snapshot(c)["parent_id"], b_id)
        moved = self.exchange.move_tree_node(self.a, c_id, a_id, chain["revision"])
        self.assertEqual(moved["template"], "custom")
        self.assertEqual(moved["links"], star["links"])
        detached = self.exchange.move_tree_node(self.a, c_id, "", moved["revision"])
        self.assertEqual(detached["links"], [{"parent_id": a_id, "child_id": b_id}])
        self.assertEqual(self.exchange.move_tree_node(self.a, c_id, b_id, detached["revision"])["links"],
                         chain["links"])

    def test_tree_creation_rejects_external_binding_without_enrolling_members(self):
        third = self.exchange.register("C")
        self.exchange.change_binding(self.b, third["token"], bind=True)
        with self.assertRaisesRegex(SessionConflict, "组外绑定"):
            self.exchange.create_tree(self.a, [self.b], "star")
        self.assertIsNone(self.exchange.tree(self.a))
        self.assertIsNone(self.exchange.tree(self.b))
        self.assertEqual(self.exchange.snapshot(third["token"])["parent_id"], self.child["session_id"])

    def test_claim_skips_busy_old_route_and_serves_ready_new_parent(self):
        self.exchange = SessionExchange(self.store.connect, stage_timeout=3, queue_timeout=10,
                                        inbox_capacity=1, clock=lambda: self.now)
        registered = {"A": self.parent, "B": self.child}
        registered.update({label: self.exchange.register(label) for label in "CDE"})
        tokens = {label: item["token"] for label, item in registered.items()}
        ids = {label: item["session_id"] for label, item in registered.items()}
        tree = self.exchange.create_tree(self.a, [tokens[label] for label in "BCDE"], "star")
        edges = [{"parent_id": ids[parent], "child_id": ids[child]} for parent, child in ("AB", "AD", "AE", "BC")]
        tree = self.exchange.configure_tree(self.a, "custom", [], edges, tree["revision"])
        self.exchange.inbox_flow(self.a)
        old_id = self.delegate("old request")
        running = self.exchange.claim(self.b)
        sub = self.exchange.delegate(self.b, ids["C"], "nested evidence",
                                     upstream={key: running[key] for key in ("task_id", "attempt", "stage")})
        self.exchange.claim(tokens["C"])
        filler = self.exchange.delegate(self.a, ids["E"], "occupy an A inbox slot")
        self.exchange.claim(tokens["E"])
        self.exchange.result(tokens["E"], filler["task_id"], 1, "completed", "fill")
        self.exchange.move_tree_node(self.a, ids["B"], ids["D"], tree["revision"])
        self.exchange.result(tokens["C"], sub["task_id"], 1, "completed", "evidence")

        current = self.exchange.delegate(tokens["D"], ids["B"], "new request")["task_id"]
        self.assertEqual(self.exchange.claim(self.b)["task_id"], current)
        self.exchange.result(self.b, current, 1, "completed", "for D")
        self.assertIsNone(self.exchange.claim(self.b))
        self.exchange.task_status(self.a, filler["task_id"], acknowledge=True)
        resumed = self.exchange.claim(self.b)
        self.assertEqual((resumed["task_id"], resumed["parent_id"], resumed["stage"]), (old_id, ids["A"], 2))

    def test_batch_validation_is_atomic_and_status_is_private_to_parent(self):
        c = self.exchange.register("C")
        tasks = [{"child_id": item["session_id"], "instruction": "check"}
                 for item in (self.child, c)]
        with self.assertRaises(PermissionError):
            self.exchange.delegate_many(self.a, tasks)
        self.assertIsNone(self.exchange.claim(self.b))
        with self.assertRaisesRegex(ValueError, "只接收一项"):
            self.exchange.delegate_many(self.a, [tasks[0], tasks[0]])
        self.exchange.change_binding(self.a, c["token"], bind=True)
        batch = self.exchange.delegate_many(self.a, tasks)
        with self.assertRaises(PermissionError):
            self.exchange.batch_status(self.b, batch["batch_id"])
        self.assertEqual([item["status"] for item in self.exchange.batch_status(self.a, batch["batch_id"])["tasks"]],
                         ["queued", "queued"])

    def test_intermediate_batch_resumes_after_both_children_and_handles_clarification(self):
        c, d = [self.exchange.register(label) for label in "CD"]
        for child in (c, d):
            self.exchange.change_binding(self.b, child["token"], bind=True)
        original = self.delegate("combine two checks")
        outer = self.exchange.claim(self.b)
        upstream = {key: outer[key] for key in ("task_id", "attempt", "stage")}
        batch = self.exchange.delegate_many(self.b, [
            {"child_id": child["session_id"], "instruction": "check"} for child in (c, d)
        ], upstream=upstream)
        first, second = [self.exchange.claim(child["token"]) for child in (c, d)]
        self.exchange.result(c["token"], first["task_id"], 1, "completed", "first check")
        self.assertIsNone(self.exchange.claim(self.b))
        self.exchange.result(d["token"], second["task_id"], 1, "needs_clarification", "Which year?")
        waiting = self.exchange.batch_status(self.b, batch["batch_id"])
        self.assertEqual(waiting["status"], "pending")
        outer = self.exchange.claim(self.b)
        self.assertEqual([item["status"] for item in outer["subtask_results"]], ["completed", "needs_clarification"])
        upstream["stage"] = outer["stage"]
        self.exchange.clarify(self.b, second["task_id"], "2026", upstream=upstream)
        self.assertIsNone(self.exchange.claim(self.b))
        retry = self.exchange.claim(d["token"])
        self.exchange.result(d["token"], retry["task_id"], retry["attempt"], "completed", "second check")
        outer = self.exchange.claim(self.b)
        self.assertEqual(outer["task_id"], original)
        self.assertEqual([item["content"]["output"] for item in outer["subtask_results"]],
                         ["first check", "second check"])
        self.assertEqual(self.exchange.batch_status(self.b, batch["batch_id"])["status"], "finished")

    def test_batch_schema_migrates_legacy_subtask_links(self):
        with self.store.connect() as db:
            db.execute("DROP TABLE agent_subtasks")
            db.execute("""CREATE TABLE agent_subtasks (
                task_id TEXT PRIMARY KEY REFERENCES agent_tasks(id), upstream_id TEXT NOT NULL,
                upstream_attempt INTEGER NOT NULL, upstream_stage INTEGER NOT NULL,
                UNIQUE(upstream_id, upstream_attempt, upstream_stage)
            )""")
        c = self.exchange.register("C")
        self.exchange.change_binding(self.b, c["token"], bind=True)
        root = self.delegate("legacy task")
        self.exchange.claim(self.b)
        linked = self.exchange.delegate(self.b, c["session_id"], "old subtask",
                                        upstream={"task_id": root, "attempt": 1, "stage": 1})
        SessionExchange(self.store.connect, stage_timeout=3)
        with self.store.connect() as db:
            row = db.execute("SELECT upstream_id FROM agent_subtasks WHERE task_id=?", (linked["task_id"],)).fetchone()
            self.assertEqual(row["upstream_id"], root)
            self.assertFalse(any(index["origin"] == "u" for index in db.execute("PRAGMA index_list(agent_subtasks)")))


class SessionWorkflowTest(unittest.TestCase):
    def test_one_user_turn_fans_out_and_automatically_summarizes_partial_timeout(self):
        skill_name = "tree-session-collaboration"
        skill_path = SESSION_SKILL_PATH
        skill = NodeSkill.from_file(skill_name, skill_path)
        answered = Event()
        outcomes = []
        self_case = self
        now = [100.0]

        class ParentModel:
            supports_skill_tools = True

            def choose_action(self, system, prompt, tools, *, tool_result=None):
                if tool_result is None:
                    return {"name": "load_skill", "arguments": {"name": skill_name}, "tool_call_id": "skill"}
                payload = json.loads(prompt)
                self_case.assertIn("delegate_many", {tool["function"]["name"] for tool in tools})
                return {"name": "delegate_many", "arguments": {"tasks": [
                    {"child_id": child["child_id"], "instruction": child["child_label"] + " check", "context": ""}
                    for child in sorted(payload["children"], key=lambda child: child["child_label"])
                ]}}

            def answer(self, system, prompt):
                task = json.loads(prompt)
                self_case.assertEqual(task["user_request"], "让 B 算成本，C 独立复核，然后汇总")
                self_case.assertEqual([(row["child_label"], row["status"]) for row in task["child_results"]],
                                      [("B", "completed"), ("C", "overall_timeout")])
                return task["child_results"][0]["result"]["output"] + "。C 复核超时。"

        def collect(value):
            if isinstance(value, dict) and "answer" in value:
                outcomes.append(value)
                answered.set()

        with tempfile.TemporaryDirectory() as scratch:
            harness = Harness(Store(Path(scratch) / "test.db"), Model())
            harness.sessions = SessionExchange(harness.store.connect, stage_timeout=3, queue_timeout=10,
                                               inbox_capacity=1, clock=lambda: now[0])
            with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(harness)) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    port = server.server_port
                    register = SessionClient(port)
                    auth = {label: register.request("", {"label": label}) for label in "ABC"}
                    clients = {label: SessionClient(port, record["token"]) for label, record in auth.items()}
                    parent = SessionAgent(clients["A"], ParentModel(), skill)
                    for label in "BC":
                        clients["A"].request("/bind", {"child_token": auth[label]["token"]})
                    with SessionRuntime(parent, collect, interval=0.04):
                        batch = parent.turn("让 B 算成本，C 独立复核，然后汇总")["answer"]
                        first = clients["B"].request("/claim", {})["task"]
                        second = clients["C"].request("/claim", {})["task"]
                        self.assertEqual([first["task_id"], second["task_id"]],
                                         [item["task_id"] for item in batch["tasks"]])
                        clients["B"].request("/result", {"task_id": first["task_id"], "attempt": 1,
                                                        "status": "completed", "content": "总价 404 元"})
                        self.assertFalse(answered.wait(0.2))
                        now[0] += 3
                        self.assertFalse(answered.wait(0.2))
                        now[0] = second["hard_deadline_at"]
                        self.assertTrue(answered.wait(4))
                        self.assertEqual(outcomes, [{
                            "batch_id": batch["batch_id"], "answer": "总价 404 元。C 复核超时。",
                            "missing": [{"task_id": second["task_id"], "child_label": "C", "status": "overall_timeout"}],
                        }])
                finally:
                    server.shutdown()
                    thread.join()
                    harness.close()

    def test_rebind_during_stage_replans_once_and_returns_to_old_parent_despite_new_busy(self):
        skill_name = "tree-session-collaboration"
        skill_path = SESSION_SKILL_PATH
        skill = NodeSkill.from_file(skill_name, skill_path)
        observed = []
        self_case = self

        class IntermediateModel:
            supports_skill_tools = True

            def choose_action(self, system, prompt, tools, *, tool_result=None):
                if tool_result is None:
                    return {"name": "load_skill", "arguments": {"name": skill_name}, "tool_call_id": "skill"}
                data = json.loads(prompt)
                if data["task"].get("subtask_results"):
                    self_case.assertEqual(data["task"]["subtask_results"][0]["content"]["output"], "F checked")
                    return {"name": "submit_result", "arguments": {"output": "for the original A"}}
                [child] = data["children"]
                observed.append((child["child_label"], data["task"]["deadline"]))
                if len(observed) == 1:
                    self_case.assertEqual(child["child_label"], "C")
                    configure([("A", "B"), ("A", "C"), ("A", "D"), ("D", "E"), ("B", "F")])
                else:
                    self_case.assertEqual(child["child_label"], "F")
                    self_case.assertIn("topology_notice", data)
                return {"name": "delegate", "arguments": {
                    "child_id": child["child_id"], "instruction": "check the task", "context": "",
                }}

        def configure(pairs):
            tree = clients["A"].request("/tree")
            return clients["A"].request("/tree", {
                "template": "custom", "revision": tree["revision"], "links": [
                    {"parent_id": credentials[parent]["session_id"], "child_id": credentials[child]["session_id"]}
                    for parent, child in pairs
                ],
            })

        def complete(label, content):
            client = clients[label]
            task = client.request("/claim", {})["task"]
            client.request("/result", {
                "task_id": task["task_id"], "attempt": task["attempt"], "stage": task["stage"],
                "status": "completed", "content": content,
            })
            return task["task_id"]

        with tempfile.TemporaryDirectory() as scratch, patch.dict("os.environ", {"AGENT_SESSION_INBOX_CAPACITY": "1"}):
            harness = Harness(Store(Path(scratch) / "test.db"), Model())
            self.addCleanup(harness.close)
            with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(harness)) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    port = server.server_port
                    register = SessionClient(port)
                    credentials = {label: register.request("", {"label": label}) for label in "ABCDEF"}
                    clients = {label: SessionClient(port, auth["token"]) for label, auth in credentials.items()}
                    clients["A"].request("/tree/create", {
                        "member_tokens": [credentials[label]["token"] for label in "BCDEF"],
                    })
                    configure([("A", "B"), ("A", "D"), ("B", "C"), ("D", "E")])
                    clients["D"].request("/flow", {})
                    clients["D"].request("/delegate", {"child_id": credentials["E"]["session_id"],
                                                       "instruction": "fill D's inbox"})
                    complete("E", "occupies D's inbox")
                    original = clients["A"].request("/delegate", {"child_id": credentials["B"]["session_id"],
                                                                  "instruction": "synthesize a child result"})
                    middle = SessionAgent(clients["B"], IntermediateModel(), skill)
                    first_stage = middle.step()
                    self.assertEqual(first_stage["status"], "waiting_subtask")
                    self.assertEqual([label for label, _ in observed], ["C", "F"])
                    self.assertEqual(observed[0][1], observed[1][1])
                    self.assertIsNone(clients["C"].request("/claim", {})["task"])
                    tree = clients["A"].request("/tree")
                    clients["A"].request("/tree/move", {"child_id": credentials["B"]["session_id"],
                                                       "parent_id": credentials["D"]["session_id"],
                                                       "revision": tree["revision"]})
                    self.assertEqual(complete("F", "F checked"), first_stage["subtask_id"])
                    state = clients["B"].request("/inbox")
                    self.assertEqual(state["parent_signal"], "busy")
                    self.assertEqual(middle.step(received=state)["status"], "completed")
                    answer = clients["A"].request("/task-status", {"task_id": original["task_id"]})
                    self.assertEqual(answer["result"], {"output": "for the original A"})
                    self.assertEqual(clients["D"].request("/flow", {})["signal"], "busy")
                finally:
                    server.shutdown()
                    thread.join()

    def test_only_root_gets_tree_tools_and_can_apply_templates_through_chat(self):
        skill_name = "tree-session-collaboration"
        skill = NodeSkill.from_file(skill_name, SESSION_SKILL_PATH)
        test_case = self

        class TopologyModel:
            supports_skill_tools = True

            def choose_action(self, role, prompt, tools, *, tool_result=None):
                if tool_result is None:
                    return {"name": "load_skill", "arguments": {"name": skill_name}, "tool_call_id": "loaded"}
                body = json.loads(prompt)
                offered = {tool["function"]["name"] for tool in tools}
                if "tree" not in body:
                    test_case.assertEqual(offered, {"delegate"})
                    return "当前会话只有委托权限"
                test_case.assertTrue({"configure_tree", "move_tree_node"} <= offered)
                test_case.assertNotIn("token", prompt)
                ids = {member["label"]: member["session_id"] for member in body["tree"]["members"]}
                question = body["user_request"]
                if question == "切换链型 A B C D":
                    return {"name": "configure_tree", "arguments": {
                        "template": "chain", "order": [ids[key] for key in "ABCD"], "links": [],
                    }}
                if question == "A 管 B C，B 管 D":
                    return {"name": "configure_tree", "arguments": {
                        "template": "custom", "order": [], "links": [
                            {"parent_id": ids[parent], "child_id": ids[child]}
                            for parent, child in (("A", "B"), ("A", "C"), ("B", "D"))
                        ],
                    }}
                return {"name": "move_tree_node", "arguments": {"child_id": ids["D"], "parent_id": ids["C"]}}

        with tempfile.TemporaryDirectory() as scratch:
            harness = Harness(Store(Path(scratch) / "test.db"), Model())
            with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(harness)) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    port = server.server_port
                    auth = {label: SessionClient(port).request("", {"label": label}) for label in "ABCD"}
                    clients = {label: SessionClient(port, entry["token"]) for label, entry in auth.items()}
                    root, middle = (SessionAgent(clients[label], TopologyModel(), skill) for label in "AB")
                    clients["A"].request("/tree/create", {
                        "member_tokens": [auth[label]["token"] for label in "BCD"],
                    })
                    self.assertEqual(root.turn("切换链型 A B C D")["answer"]["template"], "chain")
                    self.assertEqual(middle.turn("请改树")["answer"], "当前会话只有委托权限")
                    with self.assertRaises(SessionRequestError) as denied:
                        clients["B"].request("/tree/move", {"child_id": auth["D"]["session_id"],
                                                            "parent_id": auth["C"]["session_id"], "revision": 2})
                    self.assertEqual(denied.exception.status, 403)
                    self.assertEqual(root.turn("A 管 B C，B 管 D")["answer"]["template"], "custom")
                    root.turn("把 D 移到 C")
                    self.assertEqual(clients["D"].request("/inbox")["parent_id"], auth["C"]["session_id"])
                finally:
                    server.shutdown()
                    thread.join()
                    harness.close()

    def test_runtime_completes_three_levels_from_one_user_turn(self):
        skill_name = "tree-session-collaboration"
        skill_path = SESSION_SKILL_PATH
        skill = NodeSkill.from_file(skill_name, skill_path)
        final = Event()
        responses = []

        class AgentModel:
            supports_skill_tools = True

            def __init__(self, label):
                self.label = label

            def choose_action(self, system, prompt, tools, *, tool_result=None):
                if tool_result is None:
                    return {"name": "load_skill", "arguments": {"name": skill_name}, "tool_call_id": "skill"}
                body = json.loads(prompt)
                results = body.get("task", {}).get("subtask_results", [])
                if self.label == "C" or results:
                    answer = "C checked" if self.label == "C" else "B used " + results[0]["content"]["output"]
                    return {"name": "submit_result", "arguments": {"output": answer}}
                [child] = body["children"]
                return {"name": "delegate", "arguments": {
                    "child_id": child["child_id"], "instruction": "check the task", "context": "",
                }}

            def answer(self, system, prompt):
                return "A used " + json.loads(prompt)["child_event"]["content"]["output"]

        def report(value):
            if isinstance(value, dict) and "answer" in value:
                responses.append(value)
                final.set()

        with tempfile.TemporaryDirectory() as scratch, patch.dict("os.environ", {"AGENT_SESSION_INBOX_CAPACITY": "1"}):
            harness = Harness(Store(Path(scratch) / "test.db"), Model())
            with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(harness)) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    port = server.server_port
                    auth = {label: SessionClient(port).request("", {"label": label}) for label in ("A", "B", "C")}
                    agents = {label: SessionAgent(SessionClient(port, auth[label]["token"]), AgentModel(label), skill)
                              for label in auth}
                    with SessionRuntime(agents["A"], report, interval=0.04), SessionRuntime(
                        agents["B"], lambda _: None, interval=0.04,
                    ), SessionRuntime(agents["C"], lambda _: None, interval=0.04):
                        agents["A"].client.request("/bind", {"child_token": auth["B"]["token"]})
                        agents["B"].client.request("/bind", {"child_token": auth["C"]["token"]})
                        original = agents["A"].turn("Please use the other agents")["answer"]["task_id"]
                        self.assertTrue(final.wait(8), "three-level workflow did not complete")
                        self.assertEqual(responses, [{"task_id": original, "answer": "A used B used C checked"}])
                finally:
                    server.shutdown()
                    thread.join()
                    harness.close()

    def test_background_receives_while_parent_is_working_and_drains_child_cache(self):
        skill_name = "tree-session-collaboration"
        load = {"name": "load_skill", "arguments": {"name": skill_name}, "tool_call_id": "skill"}
        entered = {label: Event() for label in ("A", "B", "C")}
        release = {label: Event() for label in ("A", "B", "C")}
        observed = {key: Event() for key in ("first_received", "cached", "final_b", "final_c")}
        reports = []
        submissions = []

        class Parent:
            supports_skill_tools = True

            def choose_action(self, system, prompt, tools, *, tool_result=None):
                question = json.loads(prompt)["user_request"]
                if question == "continue working":
                    entered["A"].set()
                    if not release["A"].wait(8):
                        raise AssertionError("parent did not leave the active stage")
                    return "parent activity complete"
                if tool_result is None:
                    return load
                body = json.loads(prompt)
                label = question[-1]
                return {"name": "delegate", "arguments": {
                    "child_id": next(child["child_id"] for child in body["children"]
                                     if child["child_label"] == label),
                    "instruction": f"lookup {label}", "context": "",
                }}

            def answer(self, system, prompt):
                body = json.loads(prompt)
                self_case.assertIn("自动开始的汇总阶段", system)
                self_case.assertEqual(body["user_request"][-1], body["child_event"]["content"]["output"])
                return "final " + body["child_event"]["content"]["output"]

        class Child:
            supports_skill_tools = True

            def __init__(self, label):
                self.label = label

            def choose_action(self, system, prompt, tools, *, tool_result=None):
                if tool_result is None:
                    entered[self.label].set()
                    if not release[self.label].wait(8):
                        raise AssertionError("child did not leave the active stage")
                    return load
                return {"name": "submit_result", "arguments": {"output": self.label}}

        class ObservedClient(SessionClient):
            def request(self, endpoint, data=None, **kwargs):
                result = super().request(endpoint, data, **kwargs)
                if endpoint.startswith("/inbox") and any(e["event"] == "completed" for e in result["events"]):
                    observed["first_received"].set()
                return result

        class BufferedChildClient(SessionClient):
            def request(self, endpoint, data=None, **kwargs):
                if endpoint == "/result":
                    submissions.append(data["content"])
                return super().request(endpoint, data, **kwargs)

        def parent_report(value):
            reports.append(value)
            if isinstance(value, dict) and value.get("answer") in ("final B", "final C"):
                observed["final_" + value["answer"][-1].lower()].set()

        def child_report(value):
            if isinstance(value, dict) and value.get("status") == "buffered":
                observed["cached"].set()

        self_case = self
        skill_path = SESSION_SKILL_PATH
        skill = NodeSkill.from_file(skill_name, skill_path)
        with tempfile.TemporaryDirectory() as scratch, patch.dict("os.environ", {"AGENT_SESSION_INBOX_CAPACITY": "1"}):
            harness = Harness(Store(Path(scratch) / "test.db"), Model())
            with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(harness)) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    port = server.server_port
                    register = SessionClient(port)
                    credentials = {label: register.request("", {"label": label}) for label in ("A", "B", "C")}
                    a = ObservedClient(port, credentials["A"]["token"])
                    parent = SessionAgent(a, Parent(), skill)
                    b = SessionAgent(SessionClient(port, credentials["B"]["token"]), Child("B"), skill)
                    c = SessionAgent(BufferedChildClient(port, credentials["C"]["token"]), Child("C"), skill)
                    for label in ("B", "C"):
                        a.request("/bind", {"child_token": credentials[label]["token"]})
                    with SessionRuntime(parent, parent_report, interval=0.03), ThreadPoolExecutor(1) as pool:
                        first = parent.turn("question B")["answer"]["task_id"]
                        second = parent.turn("question C")["answer"]["task_id"]
                        working = pool.submit(parent.turn, "continue working")
                        try:
                            self.assertTrue(entered["A"].wait(4))
                            with SessionRuntime(b, lambda _: None, interval=0.03), SessionRuntime(
                                c, child_report, interval=0.03,
                            ):
                                self.assertTrue(entered["B"].wait(4) and entered["C"].wait(4))
                                release["B"].set()
                                self.assertTrue(observed["first_received"].wait(4))
                                self.assertFalse(working.done())
                                self.assertEqual(a.request("/flow", {})["signal"], "busy")
                                release["C"].set()
                                self.assertTrue(observed["cached"].wait(4))
                                self.assertEqual(c._outgoing_result["content"], "C")
                                self.assertEqual(submissions, [])
                                result_events = [e for e in a.request("/inbox")["events"]
                                                 if e["event"] == "completed"]
                                self.assertEqual([e["task_id"] for e in result_events], [first])
                                release["A"].set()
                                self.assertTrue(observed["final_b"].wait(4) and observed["final_c"].wait(4))
                                self.assertEqual(submissions, ["C"])
                                self.assertEqual([r["task_id"] for r in reports
                                                  if isinstance(r, dict) and "answer" in r], [first, second])
                        finally:
                            for event in release.values():
                                event.set()
                finally:
                    server.shutdown()
                    thread.join()
                    harness.close()

    def test_configured_knowledge_requires_lookup_before_accepting_a_result(self):
        class Knowledge:
            name, scope, topics = "测试知识库", "资料范围", ("主题",)

            def lookup(self, topic):
                lookups.append(topic)
                return {"entry": "查库专用条目"}

        class TextModel:
            supports_skill_tools = False

            def answer(model, system, prompt):
                task = json.loads(prompt)
                self.assertNotIn("查库专用条目", system)
                if "knowledge_result" in task:
                    self.assertEqual(task["knowledge_result"], {"entry": "查库专用条目"})
                    return '{"name":"submit_result","arguments":{"output":"已核实"}}'
                if "skill_result" not in task:
                    return '{"name":"load_skill","arguments":{"name":"tree-session-collaboration"}}'
                self.assertNotIn("submit_result", system)
                self.assertIn("load_skill 已成功返回", system)
                if "上一次没有收到工具调用" in system and retry_succeeds:
                    return '{"name":"lookup_knowledge","arguments":{"topic":"主题"}}'
                return "没有查库工具"

        skill_path = SESSION_SKILL_PATH
        skill = NodeSkill.from_file("tree-session-collaboration", skill_path)
        tools = [_tool("submit_result", "Submit", {"output": {"type": "string"}})]
        agent = SessionAgent(None, TextModel(), skill, knowledge=Knowledge())
        lookups = []
        retry_succeeds = False
        with self.assertRaisesRegex(ValueError, "未在委托中查询"):
            agent._generate('{"task":"work"}', tools, delegated=True)
        self.assertEqual(lookups, [])
        retry_succeeds = True
        self.assertEqual(agent._generate('{"task":"work"}', tools, delegated=True),
                         ("submit_result", {"output": "已核实"}))
        self.assertEqual(lookups, ["主题"])

    def test_text_mode_loads_skill_as_task_context(self):
        class TextModel:
            supports_skill_tools = False

            def answer(model, system, prompt):
                self.assertNotIn("skill body marker", system)
                task = json.loads(prompt)
                if "skill_result" not in task:
                    self.assertIn("load_skill", system)
                    return '{"name":"load_skill","arguments":{"name":"test-skill"}}'
                self.assertEqual(task["skill_result"]["content"], "skill body marker")
                self.assertEqual(task["task"], "work")
                return '{"name":"submit_result","arguments":{"output":"done"}}'

        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "SKILL.md"
            path.write_text(
                "---\nname: test-skill\ndescription: Use on assigned tasks\n---\nskill body marker\n",
                encoding="utf-8",
            )
            agent = SessionAgent(None, TextModel(), NodeSkill.from_file("test-skill", path))
            tools = [_tool("submit_result", "Submit", {"output": {"type": "string"}})]
            self.assertEqual(agent._generate('{"task":"work"}', tools, delegated=True),
                             ("submit_result", {"output": "done"}))

    def test_skill_body_is_delivered_as_native_tool_result_not_system_content(self):
        requests = []

        def reply(request, timeout):
            requests.append(json.loads(request.data))
            if len(requests) == 1:
                message = {"content": None, "tool_calls": [{
                    "id": "skill-call", "type": "function",
                    "function": {"name": "load_skill", "arguments": '{"name":"test-skill"}'},
                }]}
            else:
                message = {"content": "stage output"}
            return BytesIO(json.dumps({"choices": [{"message": message}]}).encode())

        with tempfile.TemporaryDirectory() as scratch, patch.dict("os.environ", {
            "AGENT_MODEL_BACKEND": "openai_compatible", "AGENT_SKILL_TOOL_MODE": "native",
            "MODEL_NAME": "fixture", "MODEL_API_KEY": "fixture",
        }), patch("agent_harness.model.urllib.request.urlopen", side_effect=reply):
            path = Path(scratch) / "SKILL.md"
            path.write_text(
                "---\nname: test-skill\ndescription: Use on assigned tasks\n---\nPrivate body marker\n",
                encoding="utf-8",
            )
            agent = SessionAgent(None, Model(), NodeSkill.from_file("test-skill", path))
            tools = [_tool("submit_result", "Submit", {"output": {"type": "string"}})]
            self.assertEqual(agent._generate('{"task":"work"}', tools, delegated=True),
                             (None, "stage output"))
        initial, followup = requests
        self.assertIn("Use on assigned tasks", initial["messages"][0]["content"])
        self.assertTrue(all("Private body marker" not in payload["messages"][0]["content"]
                            for payload in requests))
        self.assertEqual([tool["function"]["name"] for tool in initial["tools"]], ["load_skill"])
        self.assertEqual([tool["function"]["name"] for tool in followup["tools"]], ["submit_result"])
        self.assertEqual([m["role"] for m in followup["messages"]], ["system", "user", "assistant", "tool"])
        self.assertEqual(followup["messages"][-1], {
            "role": "tool", "tool_call_id": "skill-call", "content": "Private body marker",
        })

    def test_bind_live_sessions_and_wait_for_child_stage_boundary(self):
        class CoordinatorModel:
            backend = "test"

            def answer(self, role, prompt):
                return "static tree remains available"

        class ParentModel:
            supports_skill_tools = True

            def answer(self, role, prompt):
                return "parent's own history"

            def choose_action(self, role, prompt, tools, *, tool_result=None):
                tool = next(tool for tool in tools if tool["function"]["name"] in ("load_skill", "delegate"))
                if tool["function"]["name"] == "load_skill":
                    return load_request
                self_case.assertEqual(tool_result[0]["tool_call_id"], "skill-call")
                self_case.assertEqual(tool_result[1], skill.load())
                self_case.assertNotIn(skill.load(), role)
                children = json.loads(prompt)["children"]
                self_case.assertEqual(len(children), 2)
                [reviewer] = [
                    child for child in children
                    if child["profile"] and "核对输出约束" in child["profile"]["capabilities"]
                ]
                child_id = reviewer["child_id"]
                self_case.assertEqual(reviewer["runtime"]["model_name"], "fixture-reviewer")
                self_case.assertIn(child_id, tool["function"]["parameters"]["properties"]["child_id"]["enum"])
                return {"name": "delegate", "arguments": {
                    "child_id": child_id, "instruction": "补充恢复策略", "context": "任务可重试",
                }}

        class ChildModel:
            supports_skill_tools = True
            backend = "test"
            model = "fixture-reviewer"

            def answer(self, role, prompt):
                if json.loads(prompt)["user_request"] == "一个正在运行的任务":
                    started.set()
                    if not release.wait(5):
                        raise AssertionError("test failed to release the active turn")
                return "B 自己的分析"

            def choose_action(self, role, prompt, tools, *, tool_result=None):
                if tools[0]["function"]["name"] == "publish_profile":
                    self_case.assertIn("本会话角色：约束审核员", role)
                    self_case.assertNotIn(skill.load(), role)
                    return {"name": "publish_profile", "arguments": REVIEW_PROFILE}
                if tools[0]["function"]["name"] == "load_skill":
                    return load_request
                self_case.assertEqual(tool_result[1], skill.load())
                self_case.assertNotIn(skill.load(), role)
                body = json.loads(prompt)
                if body["task"]["instruction"] == "超出职责的任务":
                    return {"name": "decline_task", "arguments": {"reason": "这项任务与当前职责冲突"}}
                self_case.assertTrue(any(item["answer"] == "B 自己的分析" for item in body["history"]))
                self_case.assertNotIn("parent's own history", prompt)
                self_case.assertEqual(body["task"]["instruction"], "补充恢复策略")
                return {"name": "submit_result", "arguments": {"output": "B 的恢复策略"}}

        self_case = self
        load_request = {"name": "load_skill", "arguments": {"name": "tree-session-collaboration"},
                        "tool_call_id": "skill-call"}
        started, release = Event(), Event()
        skill_path = SESSION_SKILL_PATH
        skill = NodeSkill.from_file("tree-session-collaboration", skill_path)
        with tempfile.TemporaryDirectory() as scratch:
            harness = Harness(Store(Path(scratch) / "test.db"), CoordinatorModel())
            with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(harness)) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                port = server.server_port
                try:
                    register = SessionClient(port)
                    a = register.request("", {"label": "A"})
                    b = register.request("", {"label": "B"})
                    c = register.request("", {"label": "C"})
                    client_a, client_b = SessionClient(port, a["token"]), SessionClient(port, b["token"])
                    parent = SessionAgent(client_a, ParentModel(), skill)
                    child = SessionAgent(client_b, ChildModel(), skill, role_prompt="约束审核员")
                    self.assertEqual(child.initialize()["profile"]["capabilities"], ["核对输出约束"])
                    public = client_a.request("/catalog")["sessions"]
                    self.assertEqual([item["session_id"] for item in public], [b["session_id"]])
                    self.assertNotIn("token", public[0])
                    parent.turn("先独立工作")
                    child.turn("先独立分析")
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        running = pool.submit(child.turn, "一个正在运行的任务")
                        try:
                            self.assertTrue(started.wait(2))
                            client_a.request("/bind", {"child_token": c["token"]})
                            client_a.request("/bind", {"child_token": b["token"]})
                            task_id = parent.turn("请给 B 派发任务")["answer"]["task_id"]
                            receipt = pool.submit(child.step)
                            self.assertFalse(receipt.done())
                            events = client_a.request("/inbox")["events"]
                            self.assertNotIn("claimed", [row["event"] for row in events])
                        finally:
                            release.set()
                        self.assertEqual(running.result(3)["answer"], "B 自己的分析")
                        self.assertEqual(receipt.result(3)["status"], "completed")
                    output = [row for row in parent.inbox()["events"] if row["event"] == "completed"]
                    self.assertEqual(output[0]["task_id"], task_id)
                    self.assertEqual(output[0]["content"]["output"], "B 的恢复策略")
                    declined = client_a.request("/delegate", {
                        "child_id": b["session_id"], "instruction": "超出职责的任务",
                    })
                    self.assertEqual(child.step()["status"], "declined")
                    [event] = [row for row in parent.inbox()["events"] if row["event"] == "declined"]
                    self.assertEqual(event["task_id"], declined["task_id"])
                    self.assertEqual(event["content"]["reason"], "这项任务与当前职责冲突")
                    with self.assertRaises(SessionRequestError) as denied:
                        register.request("/inbox")
                    self.assertEqual(denied.exception.status, 403)
                    request = Request(
                        f"http://127.0.0.1:{port}/ask", b'{"question":"hi"}',
                        headers={"Content-Type": "application/json"},
                    )
                    with urlopen(request, timeout=5) as answer:
                        self.assertEqual(json.load(answer)["answer"], "static tree remains available")
                finally:
                    server.shutdown()
                    thread.join()
                    harness.close()
