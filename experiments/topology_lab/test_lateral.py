import unittest

from .cases import LINKS, NODES
from .lateral_cases import case, prompt
from .lateral_report import analyze, answer, correct


class LateralTests(unittest.TestCase):
    def test_answers(self):
        self.assertEqual(
            case("27", 1)[2],
            {
                "A": 2,
                "B": 130,
                "C": 132,
                "D": {"K41": 40, "K93": 30},
                "E": {"K41": 38, "K93": 34},
            },
        )
        self.assertEqual(
            case("27", 2)[2],
            {"A": 1, "B": 128, "C": 129, "D": {"K93": 30}, "E": {"K93": 31}},
        )
        self.assertEqual(case("28", 1)[2]["A"], list("CDE"))
        self.assertEqual(case("28", 2)[2]["A"], list("BCDE"))
        for num, other in [("29a", "E"), ("29b", "B")]:
            truth = case(num, 1)[2]
            self.assertEqual(truth[other], [-3, 7])
            self.assertEqual(truth["D"], truth[other])
            self.assertEqual(
                sorted(v for v in truth.values() if isinstance(v, int)), [75, 93, 100]
            )

    def test_isolation(self):
        self.assertNotIn("K93", prompt("27", 1, "A"))
        self.assertNotIn("K41", prompt("27", 2, "B"))
        self.assertNotIn("69", prompt("29b", 1, "D"))
        for number in ("27", "28", "29a", "29b"):
            for node in NODES:
                text = prompt(number, 1, node)
                for forbidden in ("横向", "优先联系", "直连", "graph_send", "平级"):
                    self.assertNotIn(forbidden, text)

    def test_strict_score(self):
        self.assertFalse(correct(True, 1))
        self.assertFalse(correct([2, 3, 1], [2, 3, True]))
        self.assertTrue(correct({"b": 1, "a": 2}, {"a": 2, "b": 1}))
        self.assertIsNone(answer({"status": "failed", "output": '{"answer":42}'}))
        self.assertIsNone(answer({"status": "completed", "output": "invalid"}))

    def test_delivery(self):
        row = {
            "key": "L27-hybrid-1",
            "complete": True,
            "edges": LINKS["hybrid"],
            "tasks": {n: [n] for n in NODES},
            "replies": {
                n: [{"task": n, "status": "completed", "output": '{"answer":2}'}]
                for n in NODES
            },
            "events": [
                {"task": n, "node": n, "event": "completed", "t": i + 1}
                for i, n in enumerate(NODES)
            ],
            "messages": [
                {"src": "D", "dst": "E", "ack": 1},
                {"src": "E", "dst": "D"},
                {"src": "B", "dst": "A"},
            ],
        }
        stats = {n: {"steps": 3} for n in NODES}
        s = analyze(row, stats)
        self.assertEqual(
            (s["ok"], s["horizontal"], s["horizontal_ack"], s["via_A"]), (1, 2, 1, 1)
        )
        row["messages"].append({"src": "A", "dst": "D"})
        with self.assertRaises(AssertionError):
            analyze(row, stats)
