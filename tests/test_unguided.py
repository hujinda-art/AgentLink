import csv
import json
import tempfile
import unittest
from pathlib import Path

from experiments.communication_lab.unguided import HERE, CUES, verify


class UnguidedTests(unittest.TestCase):
    def test_fixed_cases(self):
        cases = json.loads((HERE / "unguided_cases.json").read_text(encoding="utf8"))
        self.assertEqual({c["case"] for c in cases}, {*"abcdef", "seed", "dcheck", "echeck", "duty"})
        for case in cases:
            self.assertNotRegex(case["instruction"], CUES)

    def test_prompt_integrity(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path, index = folder / "data", folder / "index"
        cases = [dict(case="c", recipient=1, instruction="请联系工号 {staff_4}")]
        body = dict(instruction="请联系工号 " + "a"*32, context="")
        rows = [dict(run="run", case="c1", entry=event, event=event, time=i,
                     task="id", body=body if i == 0 else {"output": "ok"})
                for i, event in enumerate(("dispatched", "completed"))]
        with index.open("w", encoding="utf8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["实验", "委派者", "执行者", "任务ID", "条目ID", "事件"])
            for r in rows:
                writer.writerow(["c1", 0, 1, "id", r["entry"], r["event"]])

        def run_check():
            path.write_text("\n".join(map(json.dumps, rows)), encoding="utf8")
            return verify(path, index, cases)

        self.assertEqual(run_check(), {"c1": 1})
        body["context"] = "用黑板"
        with self.assertRaises(ValueError):
            run_check()
        body.update(context="", instruction="另一个问题")
        with self.assertRaises(ValueError):
            run_check()
        rows.pop()
        with self.assertRaises(ValueError):
            run_check()
