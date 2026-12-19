"""Exercise the installed package from an unrelated directory."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.request import urlopen

import agentlink
from agentlink.sessions.collaboration_skill import load_session_skill


class DistributionTests(unittest.TestCase):
    def test_bundled_resources(self):
        root = Path(agentlink.__file__).parent
        for mode in ("tree", "graph", "hybrid"):
            skill = load_session_skill(mode)
            self.assertEqual(skill["name"], mode + "-session-collaboration")
            self.assertTrue(skill["body"])
        self.assertEqual(len(list(root.glob("tree-node-skills/*/SKILL.md"))), 4)
        for relative in ("opencode/plugin/index.js", "opencode/plugin/core.mjs", "dsh/desktop.mjs",
                         "dsh/dsh_conversation.cjs", "host/tree_task_tools.mjs"):
            self.assertTrue((root / relative).is_file(), relative)

    def test_standalone_panel(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = work / "独立 home"
        env = dict(os.environ, AGENTLINK_HOME=str(home), AGENT_MODEL_BACKEND="demo",
                   AGENT_DB_PATH="data/harness.db", PYTHONUTF8="1")
        with subprocess.Popen([sys.executable, "-I", "-m", "agentlink", "serve", "--port", "0"],
                              cwd=work, env=env, stdout=subprocess.PIPE, text=True, encoding="utf-8",
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0) as process:
            try:
                line = process.stdout.readline()
                self.assertIn("http://127.0.0.1:", line)
                url = line.split()[4]
                for item in ("", "/panel.css", "/panel.js", "/graph.js", "/harness", "/harness.js", "/harness.css", "/api/groups"):
                    with urlopen(url + "/tree-panel" + item, timeout=5) as response:
                        self.assertTrue(response.read())
                self.assertTrue((home / "data/harness.db").is_file())
                self.assertFalse((work / "data").exists())
            finally:
                if process.poll() is None:
                    subprocess.run([sys.executable, "-I", "-m", "agentlink", "stop"],
                                   cwd=work, env=env, check=True, timeout=25, stdout=subprocess.DEVNULL)
                self.assertEqual(process.wait(timeout=10), 0)
