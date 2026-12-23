"""Verify skill delivery against real session state and editable workspace files."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from agent_sessions import GRAPH_SKILL_PATH, SESSION_SKILL_PATH
from agent_tree.skills import NodeSkill
from experiments.communication_lab.common import Lab
from tree_node_dsh.agent_runner import build_prompt


class SharedSkillTests(TestCase):
    def test_claim_and_manual_load_match_codex_and_acp(self):
        for mode, path in (("tree", SESSION_SKILL_PATH), ("graph", GRAPH_SKILL_PATH)):
            with self.subTest(mode=mode), Lab(mode, ["AB"], lambda *a, **kw: None) as lab:
                name = f"{mode}-session-collaboration"
                expected = NodeSkill.from_file(name, path)
                doc = {"name": name, "description": expected.description, "body": expected.load()}
                token = lab.t["B"]
                with self.assertRaises(PermissionError):
                    lab.host.collaboration_skill("incorrect")
                self.assertEqual(lab.host.collaboration_skill(token), doc)
                self.assertIsNone(lab.host.claim(token, include_skill=True))
                jobs = lab.dispatch("A", {"B": "check"})
                self.assertNotIn("skill", lab.host.snapshot(token)["events"][-1]["content"])
                task = lab.host.claim(token, include_skill=True)
                self.assertEqual(task["task_id"], jobs["B"])
                self.assertEqual(task["skill"], doc)
                self.assertIn(doc["body"], build_prompt(task, 60))
                lab.finish("B", task, "ok")
                self.assertEqual(lab.receive("A", jobs["B"]), "ok")
                second = lab.dispatch("A", {"B": "default client"})
                self.assertNotIn("skill", lab.claim("B", second["B"]))

    def test_edits_are_visible_and_bad_skill_does_not_consume_claim(self):
        with TemporaryDirectory() as tmp, Lab("tree", ["AB"], lambda *a, **kw: None) as lab:
            path = Path(tmp) / "SKILL.md"
            header = "---\nname: tree-session-collaboration\ndescription: test\n---\n"
            task = lab.dispatch("A", {"B": "inspect"})["B"]
            token = lab.t["B"]
            with patch("agent_sessions.collaboration_skill.SESSION_SKILL_PATH", path):
                path.write_text(header + "first", encoding="utf8")
                self.assertEqual(lab.host.collaboration_skill(token)["body"], "first")
                path.write_text(header, encoding="utf8")
                with self.assertRaises(ValueError):
                    lab.host.claim(token, include_skill=True)
                self.assertEqual(lab.host.task_status(token, task)["status"], "queued")
                path.write_text(header + "second", encoding="utf8")
                claimed = lab.host.claim(token, include_skill=True)
                self.assertEqual(claimed["skill"]["body"], "second")
                self.assertEqual(claimed["attempt"], 1)
