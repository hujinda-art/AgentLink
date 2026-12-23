import unittest

from experiments.communication_lab.ablation import run_case
from experiments.communication_lab.benefit import cases, grade, score, trial
from experiments.communication_lab.paired import analyze


class PilotTests(unittest.TestCase):
    def test_partial_scores_and_invalid_outputs(self):
        self.assertTrue(grade('{"answer":[1,-2]}', [1,-2]))
        for bad in ('', '{}', '[]', '{"answer":[true]}', '{"answer":[1.0]}', '{"answer":[1,2]}'):
            self.assertFalse(grade(bad,[1]))
        result=score('{"answer":[1,-2]}',[1,2])
        self.assertTrue(result["format_ok"])
        self.assertEqual(result["correct_fields"],1)
        self.assertFalse(result["exact"])

    def test_dry_run_same_synthetic_case_all_arms(self):
        self.assertEqual(len(list(cases(42))),24)
        row=list(cases(42))[-1]
        for arm in "ABCDE":
            result=trial(row,arm)
            self.assertTrue(result["passed"])
            self.assertEqual(result["shared"], arm=="E")
            self.assertEqual(result["calls"],[])

    def test_only_matched_pairs(self):
        batch=[dict(case="x",kind="serial",group=g,model="fixture",seed=42,
                    elapsed=2,passed=g=="C",calls=[{"tokens":4}],shared=False) for g in "ABCDE"]
        for rows in (batch[1:],batch+batch):
            with self.assertRaises(ValueError):
                analyze(rows,10)
        result=analyze(batch,10)
        self.assertEqual(result["paired"]["CB"]["points"],[100]*3)
        self.assertEqual(result["paired"]["EC"]["points"],[-100]*3)

    def test_relay_and_revision(self):
        relay=run_case("D")
        room=run_case("E",on_demand=True)
        shortcut=run_case("F")
        region=run_case("G-L3")
        self.assertEqual([x["writes"] for x in (relay,room,shortcut,region)],[4,2,2,2])
        self.assertEqual([x["visible_entries"] for x in (relay,room,shortcut,region)],[2,1,2,1])
