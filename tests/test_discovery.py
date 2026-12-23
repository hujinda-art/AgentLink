import unittest

from experiments.communication_lab.discovery import dataset, calculate, pick
from experiments.communication_lab.discovery_summary import truth, audit


class DiscoveryTests(unittest.TestCase):
    def test_source_keys(self):
        cases = dataset()
        self.assertEqual(len(cases), 24)
        for case in cases:
            before, _, _ = truth(case, False)
            keys, expected, docs = truth(case, True)
            self.assertEqual(before != keys, case["id"].startswith("D"))
            self.assertEqual(expected, calculate(case["id"][0], [docs[k][2] for k in keys]))

    def test_filter_unknown_and_duplicate(self):
        self.assertEqual(pick([True, 1, 1, 4, 3], [1, 3], 2), [1, 3])

    def test_future_revision_rejected(self):
        case = dataset(1)[3]
        node = next(iter(case["extra"]))
        early = case["docs"][node] + case["extra"][node]
        event = dict(node=node, op="select", input=dict(local=early), output="{}")
        with self.assertRaisesRegex(ValueError, "wrong local knowledge"):
            audit(case, dict(events=[event], arm="tree"))
