import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from experiments.communication_lab.knowledge import dataset
from experiments.communication_lab.common import Lab
from experiments.communication_lab.pressure import burst


class CommunicationLabTest(TestCase):
    def test_pressure_repeated_on_same_store(self):
        for mode in ("tree", "graph"):
            rows = list(burst(mode, 5, 1, 100, 0, lambda *a, **kw: None, waves=2))
            self.assertEqual([(r["delivered"], r["buffered"]) for r in rows], [(4, 3), (4, 3)])

    def test_routing_hints_are_local_and_bounded(self):
        for mode in ("tree", "graph"):
            with Lab(mode, ["AB", "AC"], lambda *a, **kw: None) as lab:
                view = lab.host.snapshot if mode == "tree" else lab.host.graph.describe
                def recent(n):
                    return view(lab.t[n])["query_context"]["recent_queries"]
                for i in range(13):
                    task = lab.dispatch("A", {"B": f"{i}-" + "测"*160})["B"]
                    work = lab.claim("B", task)
                    self.assertEqual(recent("A")[0]["status"], "running")
                    lab.finish("B", work, "ok")
                    lab.receive("A", task)
                rows = recent("A")
                self.assertEqual(len(rows), 12)
                self.assertEqual(rows[0]["task_id"], task)
                self.assertTrue(rows[0]["truncated"])
                self.assertEqual(len(rows[0]["instruction_preview"]), 120)
                self.assertEqual(rows[0]["status"], "completed")
                self.assertEqual(recent("B"), [])
                self.assertEqual(recent("C"), [])
                if mode == "tree":
                    lab.host.change_binding(lab.t["A"], lab.t["B"], bind=False)
                else:
                    lab.host.configure_graph(lab.t["A"], "custom", [], 1)
                self.assertEqual(recent("A"), [])

    def test_seed_and_missing_keys(self):
        rows = list(dataset(42))
        self.assertEqual(len(rows), 100)
        self.assertEqual(rows, list(dataset(42)))
        self.assertNotEqual(rows, list(dataset(43)))
        for r in rows:
            if r["kind"] == "缺失":
                self.assertNotIn(r["city"], r["kb"]["B"])

    def test_offline_runner(self):
        dest = Path(self.enterContext(TemporaryDirectory())) / "run"
        subprocess.run([sys.executable, "-m", "experiments.communication_lab", "--cases",
                        "transport", "knowledge", "parallel", "faults", "--rounds", "1",
                        "--scale", "0.003", "--repeats", "1", "--out", str(dest)], check=True,
                       cwd=Path(__file__).resolve().parents[1], timeout=120)
        self.assertTrue((dest/"timeline.html").is_file())
        self.assertIn("严格路由", (dest/"report.md").read_text(encoding="utf-8"))
        self.assertFalse((dest/"live").exists())
        metrics = json.loads((dest/"transport"/"metrics.json").read_text())
        self.assertEqual(metrics["graph"]["broadcast_reads"], 6)
        for item in metrics.values():
            self.assertEqual(item["blocked"], 2)
            self.assertEqual(item["results"], 6)
            self.assertEqual(item["sent"], 528)
