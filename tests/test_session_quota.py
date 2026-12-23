import unittest
from unittest.mock import Mock

from agent_sessions.client import _probe_tools
from agent_harness.session_quota import codex_limits, delay
from agent_harness.sessions import SessionConflict, SessionExchange
from experiments.communication_lab.common import Lab, stage


class QuotaTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000
        self.clock = lambda: self.now
        self.lab = self.enterContext(Lab("tree", ["XA", "AB"], lambda *a, **k: None, clock=self.clock))
        self.h = self.lab.host
        self.a, self.b = (self.lab.t[k] for k in "AB")
        self.target = self.lab.ids["B"]
        self.reader = Mock(return_value=None)

    def codex(self):
        with self.lab.store.connect() as db:
            db.execute("INSERT INTO codex_tree_sessions VALUES (?,?,?)", ("thread", self.target, self.b))

    def presence(self):
        return self.h.snapshot(self.b)["presence"]

    def test_trial_survives_restart_and_repeated_failure(self):
        job = self.lab.dispatch("A", {"B": "read"})["B"]
        work = self.lab.claim("B", job)
        self.h.report_quota(self.b, **stage(work))
        tools = _probe_tools(self.h.snapshot(self.a)["children"], None)
        self.assertEqual(tools[0]["function"]["parameters"]["properties"]["session_id"]["enum"], [self.target])
        self.now += 59
        self.assertEqual(self.h.request_recovery_probe(self.a, self.target)["presence"]["quota_probe"]["next_probe_at"], 1060)
        self.h.probe_quotas(self.reader)
        self.assertIsNone(self.h.claim(self.b))
        self.now += 1
        self.h.probe_quotas(self.reader)
        self.assertEqual(self.presence()["quota_probe"]["phase"], "trial")
        retry = self.lab.claim("B", job)
        self.assertGreater(retry["stage"], work["stage"])
        self.h.report_quota(self.b, **stage(retry))
        self.h = self.lab.host = SessionExchange(self.lab.store.connect, stage_timeout=240, clock=self.clock)
        self.assertEqual(self.presence()["quota_probe"]["next_probe_at"], 1180)
        self.now = 1180
        self.h.probe_quotas(self.reader)
        self.lab.finish("B", self.lab.claim("B", job), "ok")
        self.assertNotIn("quota_probe", self.presence())
        self.reader.assert_not_called()
        self.assertEqual(delay(1000), 1800)

    def test_native_reset_external(self):
        job = self.lab.dispatch("A", {"B": "read"})["B"]
        self.h.report_quota(self.b, **stage(self.lab.claim("B", job)), reset_at=4000)
        self.now = 3999
        self.h.request_recovery_probe(self.a, self.target)
        self.h.probe_quotas(self.reader)
        self.assertEqual(self.presence()["status"], "suspended")
        self.now += 1
        self.h.probe_quotas(self.reader)
        self.assertEqual(self.presence()["quota_probe"]["phase"], "trial")
        self.reader.assert_not_called()

    def test_codex_windows_and_early_read(self):
        self.codex()
        self.h.node_control(self.b, "suspend", "usage_limit_exceeded")
        self.reader.return_value = {"rateLimits": {"primary": {"usedPercent": 100, "resetsAt": 1300},
                                                   "secondary": {"usedPercent": 100, "resetsAt": 1600}}}
        self.h.probe_quotas(self.reader)
        self.assertEqual(self.presence()["quota_probe"]["next_probe_at"], 1600)
        self.h.request_recovery_probe(self.a, self.target)
        self.h.probe_quotas(self.reader)
        self.reader.assert_called_once()
        self.now += 60
        self.h.request_recovery_probe(self.a, self.target)
        self.reader.return_value = None
        self.h.probe_quotas(self.reader)
        self.assertEqual(self.presence()["quota_probe"]["next_probe_at"], 1600)
        self.now += 60
        self.h.request_recovery_probe(self.a, self.target)
        self.reader.return_value = {"ordinaryUsageAllowed": True, "rateLimits": {"primary": {"usedPercent": 4}}}
        self.h.probe_quotas(self.reader)
        self.assertNotIn("quota_probe", self.presence())
        self.assertNotEqual(self.presence()["status"], "suspended")

    def test_unknown_codex_and_stale_read(self):
        self.codex()
        self.h.node_control(self.b, "suspend", "usage_limit_exceeded")
        self.h.probe_quotas(self.reader)
        self.assertEqual(self.presence()["quota_probe"]["next_probe_at"], 1060)
        self.now += 60
        def replace():
            self.h.node_control(self.b, "resume")
            self.h.node_control(self.b, "suspend", "manual")
            return {"rateLimits": {"primary": {"usedPercent": 0}}}
        self.h.probe_quotas(replace)
        self.assertEqual(self.presence()["reason"], "manual")
        self.assertNotIn("quota_probe", self.presence())

    def test_limit_without_timestamp(self):
        self.codex()
        self.h.node_control(self.b, "suspend", "usage_limit_exceeded")
        self.reader.return_value = {"ordinaryUsageAllowed": False, "rateLimits": {"primary": {"usedPercent": 20}}}
        self.h.probe_quotas(self.reader)
        self.now += 120
        self.h.probe_quotas(self.reader)
        self.assertEqual(self.presence()["status"], "suspended")
        self.assertGreater(self.presence()["quota_probe"]["next_probe_at"], self.now)
        self.assertEqual(codex_limits({"rateLimits": {"primary": {}}}, self.now), (None, None))

    def test_upgrade_paused_database_and_takeover(self):
        job = self.lab.dispatch("A", {"B": "read"})["B"]
        self.h.report_quota(self.b, **stage(self.lab.claim("B", job)))
        self.h.task_control(self.a, job, "takeover")
        with self.lab.store.connect() as db:
            db.execute("DROP TABLE agent_quota_probes")
        self.h = SessionExchange(self.lab.store.connect, stage_timeout=240, clock=self.clock)
        self.assertEqual(self.presence()["quota_probe"]["next_probe_at"], 1060)
        self.now += 60
        self.h.probe_quotas(self.reader)
        self.assertEqual(self.h.task_status(self.a, job)["status"], "taken_over")
        self.assertIsNone(self.h.claim(self.b))

    def test_access(self):
        with self.assertRaises(SessionConflict):
            self.h.request_recovery_probe(self.lab.t["X"], self.target)
        self.h.change_binding(self.a, self.b, bind=False)
        with self.assertRaises(SessionConflict):
            self.h.request_recovery_probe(self.a, self.target)
        for mode in ("hybrid", "graph"):
            h = self.h
            admin, parent, node, peer = [h.register(k + mode) for k in "MNOP"]
            links = [{"parent_id": parent["session_id"], "child_id": node["session_id"]}]
            h.create_graph(admin["token"], [n["token"] for n in (parent, node, peer)], "custom",
                           [{"source_id": node["session_id"], "target_id": peer["session_id"]}],
                           admin["session_id"], topology=mode, links=links if mode == "hybrid" else None)
            for actor in [admin, parent, peer]:
                tools = _probe_tools([], h.graph.describe(actor["token"]))
                self.assertEqual(bool(tools), mode == "hybrid" and actor != peer)
                if mode == "hybrid" and actor != peer:
                    h.request_recovery_probe(actor["token"], node["session_id"])
                else:
                    with self.assertRaises(SessionConflict):
                        h.request_recovery_probe(actor["token"], node["session_id"])
            with self.assertRaises(SessionConflict):
                h.request_recovery_probe(admin["token"], self.target)
