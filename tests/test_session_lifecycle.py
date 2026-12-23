"""Regression tests for nested work, full inboxes and end-of-attempt cleanup."""

from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from agent_harness.core import Store
from agent_harness.sessions import DispatchRequestConflict, SessionConflict, SessionExchange


def stage(task):
    return {k: task[k] for k in ("task_id", "attempt", "stage")}


class LifecycleTest(TestCase):
    def workspace_group(self, mode, capacity=8):
        self.setup_group(mode, capacity=capacity, children="ABDE")
        path = Path(self.enterContext(TemporaryDirectory()))
        self.project = path / "repo"
        self.project.mkdir()
        (self.project / "src").mkdir()
        for name, backend, root in [
            ("C", "codex", self.project), ("A", "deepseek-harness", self.project),
            ("B", "opencode", self.project / "src"), ("D", "codex", path / "repo-two"),
            ("E", "codex", self.project / "src" / "..")
        ]:
            self.host.configure_runtime(self.tokens[name], backend, "", False,
                                        conversation={"workspace": str(root), "session_id": name})

    def test_native_fifo_across_adapters_and_workspace_release(self):
        for mode in ("tree", "graph"):
            self.workspace_group(mode, capacity=1)
            self.host.configure_runtime(self.tokens["B"], "opencode", "", False,
                                        conversation={"workspace": str(self.project.parent / "other"), "session_id": "B"})
            d, a, b, e = self.dispatch("C", "DABE")
            first, second, third = self.claim("D"), self.claim("A"), self.claim("B")
            self.finish("D", first)
            for n, work in [("A", second), ("B", third)]:
                self.assertTrue(self.finish(n, work, content=n)["auto_retry"])
            self.assertNotIn("wait_reason", self.view("C", e))
            self.assertEqual(self.view("C", b)["status"], "buffered")
            self.view("C", d, True)
            self.assertEqual(self.view("C", a)["result"], {"output":"A"})
            self.assertEqual(self.view("C", b)["status"], "buffered")
            self.view("C", a, True)
            self.assertEqual(self.view("C", b, True)["result"], {"output":"B"})
            self.assertFalse(self.host._result_outbox)
            self.finish("E", self.claim("E"))

    def file_jobs(self, specs):
        graph = self.mode == "graph"
        tasks = [{("peer_id" if graph else "child_id"): self.ids[n],
                  "instruction": "inspect", **spec} for n, spec in specs.items()]
        if graph:
            response = self.host.graph.request(self.tokens["C"], tasks, self.group["graph_id"], 1, "files")
        else:
            response = self.host.delegate_many(self.tokens["C"], tasks, request_id="files")
        return [t["task_id"] for t in response["tasks"]]

    def test_file_scopes_parallel_and_nested_path_collision(self):
        for mode in ("tree", "graph"):
            self.workspace_group(mode)
            specs = {"A": {"write_files": [r"src\main.py"], "read_files": ["config.json"]},
                     "B": {"write_files": ["main.py"]},
                     "E": {"write_files": ["other.py"], "read_files": ["config.json"]}}
            ids = self.file_jobs(specs)
            self.assertEqual(ids, self.file_jobs(specs))
            with self.assertRaises(DispatchRequestConflict):
                self.file_jobs(specs | {"A": {"write_files": ["changed.py"]}})
            with ThreadPoolExecutor(max_workers=3) as pool:
                a, b, e = pool.map(self.host.claim, [self.tokens[n] for n in "ABE"])
            self.assertNotEqual(bool(a), bool(b))
            self.assertEqual(e["write_files"], ["other.py"])
            winner, other = ("A", "B") if a else ("B", "A")
            self.assertEqual(self.view("C", ids[1 if a else 0])["wait_reason"], "workspace_busy")
            self.finish(winner, a or b)
            self.finish(other, self.claim(other))
            self.finish("E", e)

    def test_two_writers_edit_distinct_files_while_sharing_config(self):
        for mode in ("tree", "graph"):
            self.workspace_group(mode)
            (self.project / "config").write_text("shared", encoding="utf-8")
            ids = self.file_jobs({n: {"write_files": [n + ".txt"], "read_files": ["config"]} for n in "AE"})
            barrier = Barrier(2, timeout=5)

            def write(n):
                task = self.claim(n)
                prefix = (self.project / task["read_files"][0]).read_text(encoding="utf-8")
                barrier.wait()
                target = self.project / task["write_files"][0]
                target.write_text(prefix + n, encoding="utf-8")
                self.finish(n, task)

            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(write, "AE"))
            for n, task in zip("AE", ids):
                self.assertEqual(self.view("C", task)["status"], "completed")
                self.assertEqual((self.project / (n + ".txt")).read_text(encoding="utf-8"), "shared" + n)

    def test_file_read_dependencies_and_whole_workspace_fallback(self):
        for mode in ("tree", "graph"):
            self.workspace_group(mode)
            self.file_jobs({"A": {"workspace_access": "read", "read_files": ["src/config"]},
                            "E": {"write_files": ["run"], "read_files": ["src/config"]},
                            "B": {"write_files": ["config"]}})
            a, e = self.claim("A"), self.claim("E")
            self.assertIsNone(self.host.claim(self.tokens["B"]))
            self.finish("A", a)
            self.assertIsNone(self.host.claim(self.tokens["B"]))
            self.finish("E", e)
            b = self.claim("B")
            self.dispatch("C", "A")
            self.assertIsNone(self.host.claim(self.tokens["A"]))
            self.finish("B", b)
            self.finish("A", self.claim("A"))

    def test_invalid_file_batch_rolls_back_and_paths_are_rechecked(self):
        self.workspace_group("tree")
        for invalid in ("../x", r"C:\temp\x", "/x", "src", "*", "a:stream", "", "a/../b"):
            with self.assertRaises(ValueError):
                self.file_jobs({"A": {"write_files": ["valid"]}, "E": {"write_files": [invalid]}})
            self.assertIsNone(self.host.claim(self.tokens["A"]))
        for spec in ({"workspace_access": "read", "write_files": ["x"]}, {"read_files": ["x"]}):
            with self.assertRaises(ValueError):
                self.host.delegate(self.tokens["C"], self.ids["A"], "bad", **spec)
        task = self.host.delegate(self.tokens["C"], self.ids["A"], "ok", write_files=["ok"])["task_id"]
        self.host.configure_runtime(self.tokens["A"], "codex", "", False,
                                    conversation={"workspace": str(self.project/"src"), "session_id": "A"})
        self.assertIsNone(self.host.claim(self.tokens["A"]))
        self.assertEqual(self.view("C", task)["wait_reason"], "workspace_changed")

    def test_workspace_writers_are_atomic_and_siblings_independent(self):
        for mode in ("tree", "graph"):
            self.workspace_group(mode)
            a, b, d = self.dispatch("C", "ABD")
            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = pool.map(self.host.claim, [self.tokens[n] for n in "AB"])
            self.assertEqual(sum(bool(t) for t in (first, second)), 1)
            winner, other, blocked = ("A", "B", b) if first else ("B", "A", a)
            self.assertEqual(self.view("C", blocked)["wait_reason"], "workspace_busy")
            self.assertIsNone(self.host.session_pending(self.tokens[other], other)["expected"])
            self.finish("D", self.claim("D"))
            self.finish(winner, first or second)
            self.assertTrue(self.claim(other)["workspace_guarded"])

    def test_shared_read_and_release_on_timeout(self):
        for mode in ("tree", "graph"):
            self.workspace_group(mode)
            tasks = [{("child_id" if mode == "tree" else "peer_id"): self.ids[n],
                      "instruction": "inspect", "workspace_access": "read"} for n in "AB"]
            if mode == "tree":
                self.host.delegate_many(self.tokens["C"], tasks)
            else:
                self.host.graph.request(self.tokens["C"], tasks, self.group["graph_id"], 1, "read")
            a, b = self.claim("A"), self.claim("B")
            self.assertEqual(a["workspace_access"], "read")
            self.assertEqual(b["workspace_access"], "read")
            self.dispatch("C", "E")
            self.finish("B", b)
            self.assertIsNone(self.host.claim(self.tokens["E"]))
            self.now += 91
            self.assertIsNone(self.host.claim(self.tokens["E"]))
            self.assertEqual(self.view("C", a["task_id"])["status"], "overdue")
            self.finish("A", a)
            self.assertEqual(self.claim("E")["workspace_access"], "write")

    def test_workspace_handoff_and_resume(self):
        for mode in ("tree", "graph"):
            self.workspace_group(mode)
            self.dispatch("X", "C")
            c = self.claim("C")
            if mode == "tree":
                receipt = self.host.delegate(self.tokens["C"], self.ids["A"], "write",
                                             upstream=stage(c), background=True)
            else:
                receipt = self.host.graph.request(self.tokens["C"],
                    [{"peer_id": self.ids["A"], "instruction": "write"}],
                    self.group["graph_id"], 1, "nested", stage(c))
            self.assertIn("workspace_notice", receipt)
            self.assertIsNone(self.host.claim(self.tokens["A"]))
            self.host.wait_task_updates(self.tokens["C"], stage(c))
            self.finish("A", self.claim("A"))
            self.assertEqual(self.claim("C")["stage"], 2)

    def setup_group(self, mode="tree", *, capacity=1, children="AB", clock=100, timeout=90):
        path = Path(self.enterContext(TemporaryDirectory())) / "sessions.sqlite"
        self.now = clock
        self.store = Store(path)
        self.host = SessionExchange(self.store.connect, stage_timeout=timeout, clock=lambda: self.now,
                                    inbox_capacity=capacity)
        self.mode = mode
        nodes = {name: self.host.register(name) for name in ["X", "C", *children]}
        self.tokens = {name: item["token"] for name, item in nodes.items()}
        self.ids = {name: item["session_id"] for name, item in nodes.items()}
        self.counter = 0
        if mode == "graph":
            self.group = self.host.create_graph(self.tokens["X"], [self.tokens[k] for k in ["C", *children]])
        else:
            for parent, child in [("X", "C"), *(("C", key) for key in children)]:
                self.host.change_binding(self.tokens[parent], self.tokens[child], bind=True)
            self.host.inbox_flow(self.tokens["C"])

    def dispatch(self, sender, targets, parent=None, *, background=True):
        token = self.tokens[sender]
        upstream = stage(parent) if parent else None
        if self.mode == "graph":
            self.counter += 1
            receipt = self.host.graph.request(token, [
                {"peer_id": self.ids[name], "instruction": "check"} for name in targets
            ], self.group["graph_id"], self.group["revision"], f"request-{self.counter}", upstream)
        elif len(targets) == 1:
            return [self.host.delegate(token, self.ids[targets[0]], "check", upstream=upstream,
                                       background=background)["task_id"]]
        else:
            receipt = self.host.delegate_many(token, [
                {"child_id": self.ids[name], "instruction": "check"} for name in targets
            ], upstream=upstream, background=background)
        return [item["task_id"] for item in receipt["tasks"]]

    def claim(self, name):
        task = self.host.claim(self.tokens[name])
        self.assertIsNotNone(task, name)
        return task

    def finish(self, name, task, status="completed", content="done"):
        return self.host.result(self.tokens[name], **stage(task), status=status, content=content)

    def view(self, name, task_id, acknowledge=False):
        return self.host.task_status(self.tokens[name], task_id, acknowledge=acknowledge)

    def start(self, *, background=True):
        [outer] = self.dispatch("X", "C")
        coord = self.claim("C")
        a, b = self.dispatch("C", "AB", coord, background=background)
        return outer, coord, a, b

    def test_retries_and_task_message_budgets(self):
        for mode in ("tree", "graph"):
            self.setup_group(mode)
            [task_id] = self.dispatch("X", "C")
            work = self.claim("C")
            def send(kind, text, key=None):
                return self.host.send_task_message(self.tokens["X"], task_id, kind, text, key)
            receipt = send("note", "资料", "retry")
            self.assertEqual(send("note", "资料", "retry"), receipt)
            with self.assertRaises(DispatchRequestConflict):
                send("note", "changed", "retry")
            for _ in range(4):
                send("progress", "测" * 8000)
            with self.assertRaises(SessionConflict):
                send("progress", "测" * 8000)
            send("question", "哪一章？")
            self.assertEqual(len(self.host.read_task_updates(self.tokens["C"], task_id)["updates"]), 6)
            for _ in range(58):
                send("answer", "1")
            with self.assertRaises(SessionConflict):
                send("note", "extra")
            self.host.send_task_message(self.tokens["C"], task_id, "answer", "2")
            first = self.finish("C", work)
            self.assertEqual(first, self.finish("C", work))
            with self.assertRaises(SessionConflict):
                self.finish("C", work, content="different")
            self.assertEqual(len([e for e in self.host.snapshot(self.tokens["X"])["events"]
                                  if e["event"] == "completed"]), 1)

    def test_graph_replay_remains_available_after_restart(self):
        self.setup_group("graph")
        def send():
            return self.host.graph.send(self.tokens["X"], self.group["graph_id"], 1, "key", "hi",
                                        peer_id=self.ids["C"])
        first = send()
        self.assertEqual(send(), first)
        self.host = SessionExchange(self.store.connect, stage_timeout=90, clock=lambda: self.now)
        replay = send()
        self.assertEqual(replay["message_id"], first["message_id"])
        self.assertEqual(replay["status"], "queued")
        self.assertEqual(len(self.host.graph.read_messages(self.tokens["C"])["messages"]), 1)

    def test_background_stage_survives_clarification_and_both_extension_decisions(self):
        for action in ("clarify", "approve", "deny"):
            with self.subTest(action=action):
                self.setup_group()
                outer, coord, a, b = self.start()
                worker, other = self.claim("A"), self.claim("B")
                if action == "clarify":
                    self.finish("A", worker, "needs_clarification", "which table?")
                    reply = self.host.clarify(self.tokens["C"], a, "table 1", upstream=stage(coord),
                                              event_seq=self.view("C", a)["result_seq"])
                else:
                    self.host.request_extension(self.tokens["A"], **stage(worker), requested_seconds=60, reason="read")
                    reply = self.host.decide_extension(self.tokens["C"], a, self.view("C", a)["result_seq"],
                                                       60 if action == "approve" else 0, upstream=stage(coord))
                self.assertEqual(reply["upstream_status"], "running")
                self.assertEqual(self.view("X", outer)["status"], "running")
                if action != "deny":
                    self.finish("A", self.claim("A"))
                    self.view("C", a, acknowledge=True)
                self.assertEqual(self.view("C", b)["status"], "running")
                self.assertEqual(self.view("X", outer)["status"], "running")
                self.finish("B", other)
                self.assertEqual(self.finish("C", coord)["status"], "completed")

    def test_synchronous_batch_is_collected_even_when_larger_than_inbox(self):
        self.setup_group()
        outer, _, a, b = self.start(background=False)
        self.finish("A", self.claim("A"), content="one")
        self.assertEqual(self.view("X", outer)["waiting_for"], "all_subtasks")
        self.assertIsNone(self.host.claim(self.tokens["C"]))
        self.assertEqual(self.host.inbox_flow(self.tokens["C"])["unread"], 0)
        self.assertEqual(self.finish("B", self.claim("B"), content="two")["status"], "completed")
        resumed = self.claim("C")
        results = resumed["subtask_results"]
        self.assertEqual([(r["task_id"], r["content"]["output"]) for r in results], [(a, "one"), (b, "two")])
        self.finish("C", resumed)

    def test_synchronous_extension_still_yields_and_waits_for_worker(self):
        self.setup_group()
        [outer] = self.dispatch("X", "C")
        coord = self.claim("C")
        [a] = self.dispatch("C", "A", coord, background=False)
        self.host.request_extension(self.tokens["A"], **stage(self.claim("A")), requested_seconds=60, reason="read")
        coord = self.claim("C")
        reply = self.host.decide_extension(self.tokens["C"], a, self.view("C", a)["result_seq"], 60,
                                           upstream=stage(coord))
        self.assertEqual(reply["upstream_status"], "waiting_subtask")
        self.assertIsNone(self.host.claim(self.tokens["C"]))
        self.finish("A", self.claim("A"))
        self.assertEqual(self.claim("C")["task_id"], outer)

    def test_two_graph_topics_can_resume_to_consume_with_both_inboxes_full(self):
        self.setup_group("graph")
        self.dispatch("X", "C")
        self.dispatch("C", "X")
        x, c = self.claim("X"), self.claim("C")
        self.assertNotEqual(x["topic_id"], c["topic_id"])
        for parent, task, child in (("X", x, "A"), ("C", c, "B")):
            self.dispatch(parent, child, task)
            self.host.wait_task_updates(self.tokens[parent], stage(task))
            self.finish(child, self.claim(child))
        for name in "XC":
            self.assertEqual(self.host.inbox_flow(self.tokens[name])["signal"], "busy")
        restored = []
        for name in "XC":
            with self.host._connect() as db:
                expected = self.host._pending_stage(db, self.ids[name])
            self.assertIsNotNone(expected)
            self.assertEqual(expected["stage"], 2)
            resumed = self.host.claim(self.tokens[name], expected=expected)
            self.assertEqual(stage(resumed), expected)
            restored.append((name, resumed))
        for name, resumed in restored:
            updates = resumed["task_updates"]
            self.assertEqual(len(updates["updates"]), 1)
            self.host.read_task_updates(self.tokens[name], resumed["task_id"], updates["next_after"])
        for name, resumed in restored:
            self.assertEqual(self.finish(name, resumed)["status"], "completed")

    def test_ending_an_attempt_cancels_only_its_remaining_descendants(self):
        for mode in ("tree", "graph"):
            for status in ("completed", "failed", "needs_clarification"):
                with self.subTest(mode=mode, status=status):
                    self.setup_group(mode, capacity=4)
                    outer, coord, a, b = self.start()
                    self.now += 10
                    work = self.claim("A")
                    self.finish("C", coord, status)
                    self.assertEqual(self.view("X", outer)["status"], status)
                    self.assertIsNone(self.host.claim(self.tokens["B"]))
                    for task_id in (a, b):
                        self.assertEqual(self.view("C", task_id)["status"], "cancelled")
                    with self.assertRaises(SessionConflict):
                        self.finish("A", work)

    def test_hard_deadline_precedes_child_writes_even_without_sweeper(self):
        for mode in ("tree", "graph"):
            for operation in ("submit", "slot", "extend", "delegate"):
                with self.subTest(mode=mode, operation=operation):
                    self.setup_group(mode)
                    outer, _, _, _ = self.start()
                    self.now += 10
                    work = self.claim("A")
                    self.now = work["hard_deadline_at"]
                    if operation == "submit":
                        self.assertEqual(self.finish("A", work)["status"], "overall_timeout")
                    elif operation == "slot":
                        self.assertEqual(self.host.result_slot(self.tokens["A"], **stage(work))["status"], "overall_timeout")
                    elif operation == "extend":
                        with self.assertRaises(SessionConflict):
                            self.host.request_extension(self.tokens["A"], **stage(work),
                                                        requested_seconds=60, reason="more")
                    else:
                        if mode == "tree":
                            node = self.host.register("D")
                            self.tokens["D"], self.ids["D"] = node["token"], node["session_id"]
                            self.host.change_binding(self.tokens["A"], self.tokens["D"], bind=True)
                        with self.assertRaises(SessionConflict):
                            self.dispatch("A", "D" if mode == "tree" else "B", work)
                    self.assertEqual(self.view("X", outer)["status"], "overall_timeout")
                    self.assertEqual(self.view("C", work["task_id"])["status"], "overall_timeout")

    def test_new_attempt_never_returns_an_old_subtask_cursor(self):
        for mode in ("tree", "graph"):
            with self.subTest(mode=mode):
                self.setup_group(mode)
                outer, coord, _, _ = self.start()
                self.finish("A", self.claim("A"))
                self.finish("C", coord, "needs_clarification", "which year?")
                self.host.clarify(self.tokens["X"], outer, "2026", event_seq=self.view("X", outer)["result_seq"])
                retry = self.claim("C")
                self.assertEqual(retry["attempt"], 2)
                self.assertFalse(retry.get("task_updates"))
                self.assertEqual(self.host.inbox_flow(self.tokens["C"])["unread"], 0)

    def buffered_codex(self, mode):
        self.setup_group(mode, timeout=450)
        self.host.configure_runtime(self.tokens["B"], "codex", "", False)
        outer, coord, a, b = self.start()
        first, last = self.claim("A"), self.claim("B")
        self.finish("A", first)
        response = self.finish("B", last, content="last output")
        self.assertEqual(response["status"], "buffered")
        self.assertTrue(response["auto_retry"])
        return outer, coord, a, b, last

    def test_codex_automatically_redelivers_once_without_rerunning_the_stage(self):
        for mode in ("tree", "graph"):
            with self.subTest(mode=mode):
                outer, coord, a, b, last = self.buffered_codex(mode)
                with self.assertRaises(SessionConflict):
                    self.finish("B", last, content="changed")
                self.view("C", a, acknowledge=True)
                accepted = self.view("C", b)
                self.assertEqual((accepted["status"], accepted["result"]), ("completed", {"output": "last output"}))
                self.assertEqual(self.finish("B", last, content="last output")["status"], "completed")
                with self.assertRaises(SessionConflict):
                    self.finish("B", last, content="changed")
                self.assertIsNone(self.host.claim(self.tokens["B"]))
                events = self.host.read_task_updates(self.tokens["C"], outer)["updates"]
                self.assertEqual([item["task_id"] for item in events], [a, b])
                self.assertEqual(self.finish("C", coord)["status"], "completed")

    def test_durable_buffer_survives_delivery_timeout_but_not_cancellation(self):
        for reason in ("cancelled", "delivery_timeout"):
            with self.subTest(reason=reason):
                outer, coord, a, b, _ = self.buffered_codex("graph")
                if reason == "cancelled":
                    self.finish("C", coord, "failed")
                else:
                    self.now += 301
                self.view("C", a, acknowledge=True)
                if reason == "cancelled":
                    self.assertEqual(self.view("C", b)["status"], reason)
                    self.assertIsNone(self.view("C", b)["result"])
                else:
                    self.assertEqual(self.view("C", b)["status"], "completed")
                    self.assertIsNotNone(self.view("C", b)["result"])
                self.assertFalse(self.host._result_outbox)

    def test_independent_fifo_drains_only_released_capacity(self):
        self.setup_group("graph", capacity=2, children="ABDEFGHI")
        host = self.host
        left = self.dispatch("C", "ABDEF")
        right = self.dispatch("X", "GHI")
        claims = {}
        for name in "ABDEFGHI":
            host.configure_runtime(self.tokens[name], "codex", "", False)
            claims[name] = self.claim(name)
        # Third and subsequent results are buffered in arrival order, not dispatch order.
        for name in "AGBHFIED":
            self.finish(name, claims[name], content=name)
        self.finish("F", claims["F"], content="F")
        def pending(parent):
            return [key[0] for key in host._result_outbox.get(self.ids[parent], {})]
        self.assertEqual(pending("C"), left[4:1:-1])
        self.assertEqual(pending("X"), [right[2]])
        with patch.object(host, "_inbox_flow", wraps=host._inbox_flow) as flows:
            host.register("unrelated")
            flows.assert_not_called()
            cursor = self.view("C", left[1])["result_seq"]
            self.assertEqual(host.inbox_flow(self.tokens["C"], after=cursor)["unread"], 2)
            self.assertEqual({c.args[1] for c in flows.call_args_list}, {self.ids["C"]})
        self.assertEqual(pending("C"), [left[2]])
        self.assertLess(self.view("C", left[4])["result_seq"], self.view("C", left[3])["result_seq"])
        self.assertEqual(pending("X"), [right[2]])
        self.view("X", right[0], acknowledge=True)
        self.assertNotIn(self.ids["X"], host._result_outbox)
        self.assertEqual(self.view("X", right[2])["result"], {"output": "I"})
        self.assertEqual(pending("C"), [left[2]])
        self.view("C", left[4], acknowledge=True)
        self.assertFalse(host._result_outbox)

    def test_failed_redelivery_rolls_back_cursor_and_queue(self):
        for mode in ("tree", "graph"):
            outer, coord, a, b, _ = self.buffered_codex(mode)
            cursor = self.view("C", a)["result_seq"]
            host, token = self.host, self.tokens["C"]
            original = host._accept_result
            def abort(*args):
                original(*args)
                raise RuntimeError("simulated rollback")
            with patch.object(host, "_accept_result", side_effect=abort):
                with self.assertRaisesRegex(RuntimeError, "rollback"):
                    host.inbox_flow(token, after=cursor)
            self.assertEqual(host.inbox_flow(token)["after"], 0)
            self.assertEqual(self.view("C", b)["status"], "buffered")
            self.assertEqual(host.inbox_flow(token, after=cursor)["unread"], 1)
            self.assertEqual(self.view("C", b)["status"], "completed")
            self.assertFalse(host._result_outbox)

    def test_flow_cursor_delivers_pending_results_in_order_and_reports_actual_capacity(self):
        self.setup_group("graph", children="ABD")
        for name in "BD":
            self.host.configure_runtime(self.tokens[name], "codex", "", False)
        a, b, d = self.dispatch("C", "ABD")
        claims = [self.claim(k) for k in "ABD"]
        for name, task in zip("ABD", claims):
            self.finish(name, task, content=name)
        self.assertEqual(len(self.host._result_outbox[self.ids["C"]]), 2)
        for previous, current in ((a, b), (b, d)):
            ack = self.view("C", previous)["result_seq"]
            flow = self.host.inbox_flow(self.tokens["C"], after=ack)
            self.assertEqual((flow["signal"], flow["unread"]), ("busy", 1))
            self.assertEqual(self.view("C", current)["status"], "completed")
        self.assertFalse(self.host._result_outbox)
        self.assertEqual(self.host.inbox_flow(self.tokens["C"], event_seq=self.view("C", d)["result_seq"])["signal"],
                         "ready")

    def test_background_and_synchronous_work_do_not_block_each_other(self):
        self.setup_group()
        [outer] = self.dispatch("X", "C")
        coord = self.claim("C")
        self.dispatch("C", "A", coord)
        a = self.claim("A")
        self.dispatch("C", "B", coord, background=False)
        self.finish("B", self.claim("B"))
        resumed = self.claim("C")
        self.assertEqual(resumed["task_id"], outer)
        self.assertEqual(self.view("C", a["task_id"])["status"], "running")
        self.finish("A", a)
        self.assertEqual(self.finish("C", resumed)["status"], "completed")

    def test_branch_cancellation_reaches_grandchildren_and_spares_independent_requests(self):
        for mode in ("tree", "graph"):
            with self.subTest(mode=mode):
                self.setup_group(mode, children="ABD", capacity=3)
                if mode == "tree":
                    self.host.change_binding(self.tokens["C"], self.tokens["D"], bind=False)
                    self.host.change_binding(self.tokens["A"], self.tokens["D"], bind=True)
                _, coord, a, b = self.start()
                [nested] = self.dispatch("A", "D", self.claim("A"))
                [independent] = self.dispatch("X", "C")
                self.finish("C", coord, "failed")
                self.assertEqual(self.view("A", nested)["status"], "cancelled")
                self.assertEqual(self.view("C", a)["status"], "cancelled")
                self.assertEqual(self.view("C", b)["status"], "cancelled")
                self.assertEqual(self.claim("C")["task_id"], independent)
