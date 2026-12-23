import unittest

from agent_harness.codex_panel import CodexPanel
from agent_harness.sessions import SessionConflict, SessionExchange
from experiments.communication_lab.common import Lab, stage


class RecoveryTests(unittest.TestCase):
    def setup_lab(self, mode, capacity=2):
        self.now = 1000
        self.options = dict(clock=lambda: self.now, stage_timeout=90, inbox_capacity=capacity)
        lab = self.enterContext(Lab(mode, ["XC", "CA", "CB"], lambda *a, **k: None, **self.options))
        self.lab, self.h, self.t = lab, lab.host, lab.t
        self.outer = lab.dispatch("X", {"C": "aggregate"})["C"]
        self.c = lab.claim("C", self.outer)
        self.jobs = lab.dispatch("C", {"A": "a", "B": "b"}, self.c)
        self.a, self.b = (lab.claim(n, self.jobs[n]) for n in "AB")

    def restart(self):
        self.h = self.lab.host = SessionExchange(self.lab.store.connect, **self.options)
        self.h.recover_unfinished()

    def test_pause_resume_5h(self):
        for mode in ["tree", "graph"]:
            with self.subTest(mode=mode):
                self.setup_lab(mode)
                self.h.report_quota(self.t["C"], **stage(self.c))
                self.h.worker_presence(self.t["C"], "lease", True)
                self.assertEqual(self.h.snapshot(self.t["C"])["presence"]["status"], "suspended")
                self.lab.finish("A", self.a, "first")
                self.lab.finish("B", self.b, "second")
                self.now += 18000
                self.h.prune_payloads()
                self.restart()
                self.h.worker_presence(self.t["C"], "lease", True)
                self.assertIsNone(self.h.claim(self.t["C"]))
                self.h.node_control(self.t["C"], "resume")
                fresh = self.lab.claim("C", self.outer)
                self.assertEqual((fresh["stage"], fresh["attempt"]), (2, 1))
                self.assertEqual(fresh["instruction"], "aggregate")
                self.assertEqual([r["content"]["output"] for r in fresh["subtask_results"]], ["first", "second"])
                with self.assertRaises(SessionConflict):
                    self.lab.finish("C", self.c, "stale")
                self.lab.finish("C", fresh, "done")
                self.now += 18000
                self.h.prune_payloads()
                self.restart()
                self.assertEqual(self.h.task_status(self.t["X"], self.outer, True)["result"]["output"], "done")
                self.restart()
                self.h.prune_payloads()
                self.now += 61
                self.h.prune_payloads()
                self.restart()
                self.assertIsNone(self.h.task_status(self.t["X"], self.outer)["result"])

    def test_takeover(self):
        for mode in ["tree", "graph"]:
            with self.subTest(mode=mode):
                self.setup_lab(mode)
                def control(action, **kwargs):
                    return self.h.task_control(self.t["X"], self.outer, action, **kwargs)
                with self.assertRaises(SessionConflict):
                    control("takeover")
                control("suspend", reason="offline")
                with self.assertRaises(PermissionError):
                    self.h.task_control(self.t["A"], self.outer, "takeover")
                self.lab.finish("A", self.a, "early")
                self.assertFalse(control("takeover")["can_finish"])
                with self.assertRaises(SessionConflict):
                    control("finish", output="early")
                with self.assertRaises(SessionConflict):
                    control("resume")
                self.lab.finish("B", self.b, "late")
                self.now += 18000
                self.restart()
                self.h.prune_payloads()
                view = control("inspect")
                self.assertTrue(view["can_finish"])
                self.assertEqual([r["content"]["output"] for r in view["subtask_results"]], ["early", "late"])
                control("finish", output="both")
                result = self.h.task_status(self.t["X"], self.outer)["result"]
                self.assertEqual(result, {"output": "both", "taken_over_by": self.lab.ids["X"]})

    def test_lease_loss_and_fifo_recovery(self):
        self.setup_lab("tree", capacity=1)
        self.h.worker_presence(self.t["C"], "worker", True)
        self.h.inbox_flow(self.t["C"])
        self.h.configure_runtime(self.t["B"], "codex", "", False)
        self.now += 31
        self.h.prune_payloads()
        self.assertEqual(self.h.task_status(self.t["X"], self.outer)["status"], "suspended")
        self.lab.finish("A", self.a, "first")
        self.assertTrue(self.h.result(self.t["B"], **stage(self.b), status="completed", content="second")["auto_retry"])
        self.now += 18000
        self.restart()
        self.h.worker_presence(self.t["C"], "worker", True)
        self.assertEqual(self.h.task_status(self.t["C"], self.jobs["B"])["status"], "buffered")
        self.h.task_status(self.t["C"], self.jobs["A"], True)
        self.restart()
        self.assertEqual(self.h.task_status(self.t["C"], self.jobs["B"])["result"]["output"], "second")
        self.assertFalse(self.h._result_outbox)

    def test_codex_limit_is_scoped_to_original_turn(self):
        info = {"turns": [{"id": "one", "status": "failed", "error": {"codexErrorInfo": "usageLimitExceeded"}}]}
        self.assertTrue(CodexPanel._quota_turn(info, {"turn_id": "one"}, "wake"))
        self.assertFalse(CodexPanel._quota_turn(info, {"turn_id": "two"}, "wake"))


    def test_expiring_ancestor_cannot_cancel_paused_branch(self):
        self.setup_lab("tree")
        self.h.task_control(self.t["C"], self.jobs["A"], "suspend", "quota")
        self.lab.finish("B", self.b, "available")
        self.now += 18000
        self.h.prune_payloads()
        self.assertEqual(self.h.task_status(self.t["X"], self.outer)["status"], "suspended")
        self.h.task_control(self.t["X"], self.outer, "resume")
        self.assertEqual(self.lab.claim("C", self.outer)["recovery"]["reason"], "downstream_paused")
        self.h.task_control(self.t["C"], self.jobs["A"], "resume")
        self.assertEqual(self.lab.claim("A", self.jobs["A"])["stage"], 2)
