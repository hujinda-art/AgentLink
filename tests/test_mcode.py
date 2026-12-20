"""Exercise the installed MiniMax Stop hook and MCP tool in an isolated profile."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agentlink.mcode.alap_core import Store, history_home, INVOCATION


class MiniMaxTest(unittest.TestCase):
    def test_stop_to_mcp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        with patch.dict(os.environ, AGENTLINK_HOME=home, AGENTLINK_ADAPTER_HOME=home):
            for native in ("first", "second"):
                store = Store(history_home(native))
                store.set_credential("native_session_id", native)
                store.set_state("active", "1")
                store.put_task(native, 1, 1, native, {"native_session_id": native, "task_id": native})
            env = dict(os.environ, MCODE_SESSION_ID="", MINIMAX_SESSION_ID="")
            cmd = [sys.executable, "-I", "-X", "utf8", "-m"]
            hook = subprocess.run(cmd+["agentlink.mcode.alap_bridge"], cwd=home, env=env,
                                  input=json.dumps({"session_id":"second"}), text=True, encoding="utf8",
                                  capture_output=True, timeout=10)
            self.assertEqual(hook.returncode, 2, hook.stderr)
            self.assertIn("alap_route=second", hook.stderr)
            name = "alap_fetch_task"
            self.assertIn(name, hook.stderr)
            self.assertIn(name, INVOCATION)
            req = [dict(jsonrpc="2.0",id=1,method="tools/list"),
                   dict(jsonrpc="2.0",id=2,method="tools/call",
                        params=dict(name=name,arguments={"alap_route":"second"}))]
            out = subprocess.check_output(cmd+["agentlink.mcode.alap_mcp_server"], cwd=home, env=env,
                input="".join(json.dumps(x)+"\n" for x in req), text=True, encoding="utf8", timeout=10)
            tools, response = [json.loads(line)["result"] for line in out.splitlines()]
            self.assertIn(name, {x["name"] for x in tools["tools"]})
            self.assertFalse(response["isError"])
            self.assertEqual(json.loads(response["content"][0]["text"])["task"]["native_session_id"],"second")
