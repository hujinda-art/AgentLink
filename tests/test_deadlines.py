"""Virtual host time, actual SQLite and both independent-session topologies."""

from unittest import TestCase

from agent_harness.sessions import SessionConflict, SessionExchange
from experiments.communication_lab.common import Lab, stage


class DeadlineTests(TestCase):
    def start(self, mode):
        self.now = 1000
        self.opts = dict(clock=lambda: self.now, stage_timeout=10, task_timeout=30, hard_grace=15)
        self.lab = self.enterContext(Lab(mode, ["XC", "CA", "CB"], lambda *a, **kw: None, **self.opts))
        self.h = self.lab.host
        self.x, self.c = self.lab.t["X"], self.lab.t["C"]
        self.task = self.lab.dispatch("X", {"C": "summarize"})["C"]
        self.work = self.lab.claim("C", self.task)
        self.assertEqual(self.work["hard_deadline_at"], 1045)

    def view(self):
        return self.h.task_status(self.x, self.task)

    def test_reminders_once_even_across_restart_and_replay(self):
        for mode in ("tree", "graph"):
            with self.subTest(mode=mode):
                self.start(mode)
                self.now = 1010
                self.assertEqual(self.view()["status"], "overdue")
                self.assertIsNone(self.h.claim(self.c))
                self.h = self.lab.host = SessionExchange(self.lab.store.connect, **(self.opts | {"hard_grace": 300}))
                self.h.recover_unfinished()
                self.now = 1030
                self.assertEqual(self.view()["alert"], "budget_exhausted")
                self.assertEqual(self.view()["hard_remaining_seconds"], 15)
                self.assertEqual([u["event"] for u in self.h.read_task_updates(self.x, self.task)["updates"]],
                                 ["overdue", "budget_exhausted"])
                self.now = 1044.99
                self.lab.finish("C", self.work, "late")
                self.lab.finish("C", self.work, "late")
                self.assertEqual(self.lab.receive("X", self.task), "late")

    def test_direct_grant_fences_stale_alerts(self):
        for mode in ("tree", "graph"):
            with self.subTest(mode=mode):
                self.start(mode)
                self.now = 1011
                seq = self.view()["alert_seq"]
                def grant(token, alert):
                    return self.h.task_control(token, self.task, "extend", seconds=50, alert_seq=alert)
                with self.assertRaises(PermissionError):
                    grant(self.c, seq)
                self.assertEqual(grant(self.x, seq)["hard_deadline_at"], 1076)
                with self.assertRaises(SessionConflict):
                    grant(self.x, seq)
                self.now = 1050
                self.assertEqual(self.view()["status"], "running")
                self.assertEqual(self.h.read_task_updates(self.c, self.task)["updates"][-1]["event"], "time_granted")
                self.lab.finish("C", self.work, "same stage")

    def test_extension_during_grace_needs_real_budget(self):
        self.start("tree")
        self.now = 1033
        self.h.request_extension(self.c, **stage(self.work), requested_seconds=20, reason="more")
        seq = self.view()["result_seq"]
        with self.assertRaises(SessionConflict):
            self.h.decide_extension(self.x, self.task, seq, 20)
        self.h.decide_extension(self.x, self.task, seq, 20, total_extension_seconds=30)
        resumed = self.lab.claim("C", self.task)
        self.assertEqual((resumed["stage"], resumed["hard_deadline_at"]), (2, 1075))
        self.lab.finish("C", resumed, "done")

    def test_hard_boundary_preserves_delivered_evidence(self):
        for mode in ("tree", "graph"):
            with self.subTest(mode=mode):
                self.start(mode)
                jobs = self.lab.dispatch("C", {"A": "fast", "B": "slow"}, self.work)
                self.lab.finish("A", self.lab.claim("A", jobs["A"]), "evidence")
                b = self.lab.claim("B", jobs["B"])
                self.now = 1045
                self.assertEqual(self.h.result(self.c, **stage(self.work), status="completed",
                                               content="too late")["status"], "overall_timeout")
                self.assertEqual(self.h.task_status(self.c, b["task_id"])["status"], "overall_timeout")
                self.now += 18000
                self.h.prune_payloads()
                saved = self.h.task_control(self.x, self.task, "takeover")
                self.assertTrue(saved["read_only"])
                self.assertEqual(saved["subtask_results"][0]["content"]["output"], "evidence")
                self.assertEqual(self.view()["status"], "overall_timeout")

    def test_overdue_takeover(self):
        self.start("graph")
        self.now = 1011
        self.assertTrue(self.h.task_control(self.x, self.task, "takeover")["can_finish"])
        self.h.task_control(self.x, self.task, "finish", output="owner")
        with self.assertRaises(SessionConflict):
            self.lab.finish("C", self.work, "stale")

    def test_heartbeat_is_not_model_progress(self):
        self.start("tree")
        self.h.worker_presence(self.c, "adapter", True)
        self.now += 11
        self.assertEqual(self.view()["worker_presence"]["status"], "online")
        self.assertIsNone(self.view()["last_child_message_at"])
        self.h.send_task_message(self.c, self.task, "progress", "parsing")
        self.assertEqual(self.view()["last_child_message_at"], self.now)
        self.h.report_quota(self.c, **stage(self.work))
        self.h.worker_presence(self.c, "adapter", True)
        self.assertEqual(self.view()["pause"]["reason"], "usage_limit_exceeded")
        self.now += 18000
        self.assertEqual(self.view()["status"], "suspended")


    def test_reawakened_stage_can_reach_queue_timeout_before_hard_deadline(self):
        self.opts = dict(stage_timeout=10, task_timeout=30, hard_grace=15, queue_timeout=5)
        self.now = 1000
        lab = self.enterContext(Lab("tree", ["XC"], lambda *a, **kw: None, clock=lambda: self.now, **self.opts))
        task = lab.dispatch("X", {"C": "check"})["C"]
        work = lab.claim("C", task)
        lab.host.wait_task_updates(lab.t["C"], stage(work))
        self.now += 31
        lab.host.send_task_message(lab.t["X"], task, "note", "continue")
        self.assertEqual(lab.host.task_status(lab.t["X"], task)["status"], "resumable")
        self.now += 6
        self.assertEqual(lab.host.task_status(lab.t["X"], task)["status"], "queue_timeout")
