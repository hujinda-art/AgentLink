"""No real client files or credentials are used here."""
import asyncio
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import json5
import tomlkit
from ruamel.yaml import YAML

from agentlink import integrations
from agentlink.client_config import ROOT


class ClientInstallerTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = base / "客户端 home"
        self.profile = base / "host"
        self.cfg = self.home / ".codex/config.toml"
        self.oc = self.home / ".config/opencode/opencode.jsonc"
        self.dsh = self.home / ".dsh/profiles/desktop/cordis.patch.yml"
        self.skills = self.home / ".agents/skills"
        self.env = dict(os.environ, AGENTLINK_HOME=str(self.profile))
        self.original = {
            self.cfg: b'# keep\r\n[mcp_servers.other]\r\ncommand = "other"\r\n',
            self.oc: b'{// config\n"plugins": [ /* existing */ "other", ], "a": true}\n',
            self.dsh: b'# header\n- insert:\n    - id: other\n      name: existing\n',
        }
        for path, data in self.original.items():
            path.parent.mkdir(parents=True)
            path.write_bytes(data)

    def cli(self, *args, ok=True, answers=None):
        result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-m", "agentlink", *args,
                                 "--user-home", str(self.home)], cwd=self.home, env=self.env, input=answers,
                                capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout + result.stderr

    def assert_original(self):
        for path, data in self.original.items():
            self.assertEqual(path.read_bytes(), data)

    def test_installed_mcp_handshake(self):
        from mcp.client import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client
        self.cli("install", "codex")
        settings = tomlkit.loads(self.cfg.read_text(encoding="utf-8"))["mcp_servers"]["tree_desktop"]

        async def check():
            params = StdioServerParameters(**settings.unwrap())
            async with stdio_client(params) as streams:
                async with ClientSession(*streams, read_timeout_seconds=10) as session:
                    await session.discover()
                    names = {tool.name for tool in (await session.list_tools()).tools}
                    self.assertTrue({"get_tree", "get_graph", "claim_task", "return_task",
                                     "request_recovery_probe"} <= names)
        asyncio.run(check())

    def test_interactive_choose_preview_and_cancel(self):
        self.cli("install", answers="\n")
        self.cli("install", answers="1 2\nn\n")
        self.cli("install", "--dry-run", answers="a\n")
        self.assert_original()
        self.assertFalse(self.profile.exists())
        self.cli("install", answers="5\n1，3\ny\n")
        self.assertEqual(self.dsh.read_bytes(), self.original[self.dsh])
        self.assertEqual(self.cli("integrations").count("配置正常"), 2)
        self.cli("uninstall", "--all")
        self.assert_original()

    def test_all_roundtrip(self):
        self.cli("install", "--all", "--dry-run")
        self.assert_original()
        self.assertFalse(self.profile.exists())
        self.cli("install", "--all")
        self.assertEqual(self.cli("integrations").count("配置正常"), 3)
        self.assertIn("无需修改", self.cli("install", "--all"))
        servers = tomlkit.loads(self.cfg.read_text(encoding="utf-8"))["mcp_servers"]
        self.assertEqual(servers["other"]["command"], "other")
        mcp = servers["tree_desktop"]
        self.assertEqual(mcp["command"], sys.executable)
        self.assertEqual(mcp["env"]["AGENTLINK_HOME"], str(self.profile.resolve()))
        self.assertIn("--desktop-root", mcp["args"])
        self.assertEqual(len(list(self.skills.glob("*/SKILL.md"))), 3)
        doc = YAML(typ="safe").load(self.dsh.read_text(encoding="utf-8"))
        self.assertEqual(doc[1]["insert"][0]["name"], (ROOT / "dsh/desktop.mjs").as_uri())
        raw = self.oc.read_text(encoding="utf-8")
        self.assertIn("/* existing */", raw)
        plugins = json5.loads(raw)["plugins"]
        self.assertIn("other", plugins)
        self.assertIn((ROOT / "opencode/plugin").as_uri(), [p["package"] for p in plugins if isinstance(p, dict)])
        self.cli("uninstall", "--all", "--dry-run")
        self.assertEqual(self.cli("integrations").count("配置正常"), 3)
        self.cli("uninstall", "--all")
        self.assert_original()
        self.assertFalse(list(self.skills.glob("*/SKILL.md")))
        self.assertIn("无需修改", self.cli("uninstall", "--all"))

    def test_conflict_preflight_and_replacement(self):
        self.original[self.oc] = b'{"plugins":[{"package":"./tree_node_opencode/plugin"}]}'
        self.oc.write_bytes(self.original[self.oc])
        self.cli("install", "--all", ok=False)
        self.assert_original()
        self.assertFalse(self.skills.exists())
        self.cli("install", "--all", "--replace")
        self.cli("uninstall", "--all")
        self.assert_original()

    def test_unrelated_edits_preserved_and_managed_edits_blocked(self):
        self.cli("install", "--all")
        with self.cfg.open("a", encoding="utf-8") as out:
            out.write('\n[extra]\nkeep = true\n')
        with self.dsh.open("a", encoding="utf-8") as out:
            out.write('\n- insert:\n    - id: later\n')
        self.oc.write_text(self.oc.read_text(encoding="utf-8").replace('"a": true', '"a": false'), encoding="utf-8")
        self.cli("uninstall", "--all")
        self.assertTrue(tomlkit.loads(self.cfg.read_text(encoding="utf-8"))["extra"]["keep"])
        self.assertNotIn("tree_desktop", self.cfg.read_text(encoding="utf-8"))
        self.assertIn("later", self.dsh.read_text(encoding="utf-8"))
        self.assertFalse(json5.loads(self.oc.read_text(encoding="utf-8"))["a"])
        self.cli("install", "codex")
        skill = next(self.skills.glob("*/SKILL.md"))
        skill.write_text("changed")
        self.cli("integrations", "codex", ok=False)
        self.cli("uninstall", "codex", ok=False)
        self.assertEqual(skill.read_text(), "changed")
        self.assertIn("tree_desktop", self.cfg.read_text(encoding="utf-8"))

    def test_repair_missing_skill(self):
        self.cli("install", "codex")
        skill = next(self.skills.glob("*/SKILL.md"))
        original = skill.read_bytes()
        skill.unlink()
        self.cli("install", "codex")
        self.assertEqual(skill.read_bytes(), original)
        self.cli("uninstall", "codex")
        self.assert_original()

    def test_new_profile_and_explicit_target(self):
        self.cfg.unlink()
        self.oc.unlink()
        self.dsh.unlink()
        self.cli("install", "opencode")
        self.assertTrue(self.oc.with_suffix(".json").exists())
        self.assertFalse(self.cfg.exists())
        self.cli("uninstall", "opencode")
        self.assertFalse(self.oc.with_suffix(".json").exists())

    def test_sanitized_parse_error(self):
        self.oc.write_text('{"key": "private-placeholder", invalid')
        message = self.cli("install", "--all", ok=False)
        self.assertNotIn("private-placeholder", message)
        self.assertEqual(self.cfg.read_bytes(), self.original[self.cfg])

    def test_borrowed_skill_and_existing_mcp(self):
        self.original[self.cfg] += b'[mcp_servers.tree_desktop]\ncommand = "old"\n'
        self.cfg.write_bytes(self.original[self.cfg])
        src = next((ROOT / "skills").glob("*/SKILL.md"))
        target = self.skills / src.parent.name / src.name
        target.parent.mkdir(parents=True)
        target.write_bytes(src.read_bytes())
        self.cli("install", "codex", ok=False)
        self.cli("install", "codex", "--replace")
        self.cli("uninstall", "codex")
        self.assert_original()
        self.assertEqual(target.read_bytes(), src.read_bytes())

    def test_write_failure_rolls_back(self):
        write = integrations.write
        def fail(path, data):
            if path == self.dsh:
                raise PermissionError
            write(path, data)
        changes = [(path, data, b"new") for path, data in self.original.items()]
        with patch.object(integrations, "write", fail), self.assertRaises(PermissionError):
            integrations.apply(changes)
        self.assert_original()
