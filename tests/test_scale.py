import unittest

from experiments.communication_lab.scale import ARMS, run_arm, summary
from experiments.communication_lab.scale_report import crossing, compare


class ScaleTests(unittest.TestCase):
    def test_revisions_and_accounting(self):
        rows = []
        for arm in ARMS:
            group = run_arm(2, 3, arm)
            rows.extend(dict(r, rep=0) for r in group)
            final = group[-1]
            self.assertEqual(final["correct"], 6)
            self.assertEqual(final["reads"], 6)
            self.assertEqual(final["writes"], 6 if arm == "direct" else 3)
            self.assertEqual(final["body_bytes"], final["writes"] * 509)
            self.assertEqual(final["approvals"], int(arm.startswith("room")))
            self.assertEqual(final["searches"], 0 if arm == "direct" else 6 if arm.endswith("search") else 2)
        self.assertEqual(len(list(summary(rows))), 3)
        for bad in (rows[:-1], rows + rows[:1]):
            with self.assertRaises(AssertionError):
                list(summary(bad))

    def test_stable_no_duplicate_delivery(self):
        for arm in ("direct", "region", "room-search"):
            group = run_arm(2, 4, arm, stable=True)
            self.assertEqual(group[-1]["hits"], 6)
            for metric in ("writes", "reads", "searches", "approvals", "body_bytes"):
                self.assertEqual(group[0][metric], group[-1][metric])

    def test_invalid_size(self):
        with self.assertRaises(ValueError):
            run_arm(0, 2, "direct")

    def test_amortize_once_and_require_sustained_savings(self):
        rows = [dict(stable=False, rep=rep, arm=arm, n=2, rounds=i, correct=i*2,
                     ms=i*(100 if arm == "direct" else 60), approvals=int(arm=="room"))
                for rep in range(3) for arm in ("direct", "room") for i in range(1,6)]
        batch = compare(rows, ("direct","room"), 110)[False, 2, "room"]
        self.assertEqual(batch[-1]["ms"], 410)
        self.assertEqual(crossing(batch, minimum=0), 3)
        self.assertEqual(crossing(batch), 4)
        self.assertIsNone(crossing(batch[:-1]))
        batch[-1]["wins"] = 1
        self.assertIsNone(crossing(batch))
