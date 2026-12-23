"""Focused tests for the Tree child-node adapter (no model, no real Tree server)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tree_node_dsh.agent_runner import DshRunner, TaskOutcome, build_prompt
from tree_node_dsh.state import StateStore
from tree_node_dsh.worker import Worker

from .fake_tree import FakeTree


class FakeRunner:
    def __init__(self, outcome=None, error=None):
        self.calls = []
        self.outcome = outcome or TaskOutcome("completed", "ANSWER", 0.1, "end_turn")
        self.error = error

    def run(self, task, budget):
        self.calls.append((task, budget))
        if self.error is not None:
            raise self.error
        return self.outcome


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state_path = Path(self.temp.name) / "state.json"
        self.store = StateStore(self.state_path)
        self.fake = FakeTree()
        self.addCleanup(self.fake.close)

    def worker(self, runner, **kwargs):
        options = dict(label="dsh-node", backend="deepseek-harness", model_name="deepseek-v4-pro",
                       poll_interval=0.01, retry_interval=0.01, presence_interval=30.0,
                       safety_margin=5.0, once=True)
        options.update(kwargs)
        return Worker(self.fake.client(), self.store, runner, **options)

    def test_registers_once_and_reuses_identity_after_restart(self):
        runner = FakeRunner()
        self.worker(runner).run()
        self.assertEqual(self.fake.registrations, ["dsh-node"])

        second = self.worker(runner)
        second.run()
        self.assertEqual(self.fake.registrations, ["dsh-node"], "重启后不应重复注册")
        self.assertEqual(len(self.fake.runtime_calls), 2, "每次启动都应重新登记 runtime")
        self.assertEqual(self.fake.runtime_calls[-1]["backend"], "deepseek-harness")
        self.assertTrue(second.session_id)

        flags = [active for _, _, active in self.fake.presence_calls]
        self.assertEqual(flags, [True, False, True, False])

    def test_claim_execute_and_return(self):
        self.fake.add_task(instruction="只读列出目录", context="工作区在 F:\\work")
        runner = FakeRunner(TaskOutcome("completed", "目录：a, b", 1.2, "end_turn"))
        worker = self.worker(runner)
        worker.run()

        self.assertEqual(len(runner.calls), 1)
        task, budget = runner.calls[0]
        self.assertEqual(task["instruction"], "只读列出目录")
        self.assertAlmostEqual(budget, 85.0, places=3)  # min(600, 90) - 5 秒回传余量

        self.assertEqual(len(self.fake.results), 1)
        result = self.fake.results[0]
        self.assertEqual(result["task_id"], "task-1")
        self.assertEqual(result["attempt"], 1)
        self.assertEqual(result["stage"], 1)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["content"], "目录：a, b")

    def test_idle_when_no_task(self):
        runner = FakeRunner()
        worker = self.worker(runner)
        worker.run()
        self.assertEqual(worker.processed, 0)
        self.assertEqual(self.fake.results, [])
        self.assertEqual(runner.calls, [])

    def test_execution_failure_is_reported(self):
        self.fake.add_task()
        runner = FakeRunner(error=RuntimeError("模型服务不可用"))
        worker = self.worker(runner)
        worker.run()
        self.assertEqual(len(self.fake.results), 1)
        result = self.fake.results[0]
        self.assertEqual(result["status"], "failed")
        self.assertIn("模型服务不可用", result["content"])

    def test_timeout_budget_uses_overall_deadline(self):
        self.fake.add_task(remaining=20.0, stage_remaining=90.0)
        runner = FakeRunner()
        self.worker(runner).run()
        self.assertAlmostEqual(runner.calls[0][1], 15.0, places=3)

    def test_buffered_result_is_retried_without_rerunning(self):
        self.fake.buffered_results = 2
        self.fake.add_task()
        runner = FakeRunner(TaskOutcome("completed", "DONE", 0.5, "end_turn"))
        worker = self.worker(runner)
        worker.run()

        self.assertEqual(len(runner.calls), 1, "回传重试不得重新运行模型")
        self.assertEqual(len(self.fake.results), 3)
        payloads = [{k: item[k] for k in ("task_id", "attempt", "stage", "status", "content")}
                    for item in self.fake.results]
        self.assertEqual(payloads[0], payloads[1])
        self.assertEqual(payloads[1], payloads[2])
        self.assertIsNone(self.store.load().get("pending_result"))

    def test_parked_result_survives_restart(self):
        self.worker(FakeRunner()).run()
        state = self.store.load()
        state["pending_result"] = {
            "payload": {"task_id": "task-9", "attempt": 2, "stage": 3,
                        "status": "completed", "content": "缓存的产物"},
            "overall_deadline_at": 9999999999,
            "parked_at": 0,
        }
        self.store.save(state)

        runner = FakeRunner(error=AssertionError("重启后不应重新运行模型"))
        worker = self.worker(runner)
        worker.run()
        self.assertEqual(runner.calls, [])
        self.assertEqual(len(self.fake.results), 1)
        self.assertEqual(self.fake.results[0]["task_id"], "task-9")
        self.assertEqual(self.fake.results[0]["attempt"], 2)
        self.assertEqual(self.fake.results[0]["stage"], 3)
        self.assertIsNone(self.store.load().get("pending_result"))

    def test_clarification_marker_maps_to_tree_status(self):
        self.fake.add_task()
        runner = FakeRunner(TaskOutcome("needs_clarification", "需要目标分支名", 0.2, "end_turn"))
        self.worker(runner).run()
        self.assertEqual(self.fake.results[0]["status"], "needs_clarification")
        self.assertEqual(self.fake.results[0]["content"], "需要目标分支名")

    def test_prompt_carries_instruction_and_context(self):
        prompt = build_prompt({"instruction": "检查 README", "context": "项目根目录"},
                              42)
        self.assertIn("检查 README", prompt)
        self.assertIn("项目根目录", prompt)
        self.assertIn("42", prompt)
        self.assertIn("NEEDS_CLARIFICATION", prompt)

    def test_runner_reports_empty_output_as_failure(self):
        from tree_node_dsh.acp import PromptResult

        class Empty:
            session_id = "s-1"

            def prompt(self, text, timeout):
                return PromptResult("", "end_turn")

        outcome = DshRunner(Empty()).run({"instruction": "x"}, 30)
        self.assertEqual(outcome.status, "failed")
        self.assertIn("未产生", outcome.content)


if __name__ == "__main__":
    unittest.main()
