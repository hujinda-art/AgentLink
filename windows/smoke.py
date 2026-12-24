"""Exercise only the EXE in an empty profile, with no Python on the child PATH."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Timer
import tomllib
from urllib.request import urlopen


def check(folder):
    exe = folder / "AgentLink.exe"
    shutil.copyfile(Path(__file__).resolve().parents[1] / "dist/AgentLink.exe", exe)
    home = folder / "profile"
    env = dict(os.environ, USERPROFILE=str(folder), HOME=str(folder), LOCALAPPDATA=str(folder),
               CODEX_HOME=str(folder / ".codex"), DSH_HOME=str(folder / ".dsh"),
               XDG_CONFIG_HOME=str(folder / ".config"), AGENTLINK_HOME=str(home),
               AGENTLINK_PORT="0", AGENT_DB_PATH="data/harness.db", AGENT_MODEL_BACKEND="demo",
               PATH=os.environ["WINDIR"] + r"\System32", PYTHONUTF8="1")
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "AGENT_MCP_SESSION_TOKEN"):
        env.pop(key, None)
    assert not shutil.which("python", path=env["PATH"])

    def run(*args):
        result = subprocess.run(args, cwd=folder, env=env, capture_output=True, timeout=45,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            print(result.stdout, result.stderr)
            for log in (folder / "AgentLink/Desktop/launcher.log", home / "logs/agentlink.log"):
                if log.exists():
                    print(log.read_text(encoding="utf8")[-1500:])
        result.check_returncode()
        return result.stdout

    try:
        run(exe, "--start")
        state = json.loads((home / "runtime.json").read_bytes())
        run(exe, "--start")
        assert state == json.loads((home / "runtime.json").read_bytes())
        url = "http://127.0.0.1:" + str(state["port"]) + "/tree-panel"
        for path in ("", "/harness", "/harness.js", "/api/harness", "/instances.js", "/rose.css", "/api/instances"):
            with urlopen(url + path, timeout=5) as response:
                assert response.read()
        host, = (folder / "AgentLink/Desktop").glob("*/AgentLinkHost.exe")
        for target in ("codex","dsh","opencode"):
            run(host, "install", target, "--user-home", folder)
        assert len(list((folder / ".agents/skills").glob("*/SKILL.md"))) == 3
        run(exe, "--doctor")
        for name in ("dsh", "opencode", "sessions"):
            run(host, "-m", "agentlink." + name, "--help")
        settings = tomllib.loads((folder / ".codex/config.toml").read_text(encoding="utf8"))
        entry = settings["mcp_servers"]["tree_desktop"]
        assert Path(entry["command"]) == host
        messages = [
            dict(id=1, method="initialize", params=dict(protocolVersion="2025-06-18", capabilities={},
                 clientInfo=dict(name="smoke",version="1"))),
            dict(method="notifications/initialized"),
            dict(id=2, method="tools/list", params={}),
        ]
        # Mirror real MCP clients: keep stdin open while awaiting each reply.
        with subprocess.Popen([host, *entry["args"]], env=env, cwd=folder,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            timer = Timer(25, proc.kill)
            timer.start()
            replies = []
            try:
                for message in messages:
                    proc.stdin.write(json.dumps(dict(message, jsonrpc="2.0")).encode() + b"\n")
                    proc.stdin.flush()
                    if "id" in message:
                        while True:
                            line = proc.stdout.readline()
                            assert line, "MCP exited or timed out before replying"
                            reply = json.loads(line)
                            if reply.get("id") == message["id"]:
                                assert "result" in reply, reply
                                replies.append(reply)
                                break
                with urlopen(url + "/api/harness", timeout=5) as response:
                    assert json.load(response)["clients"][0]["adapter_recent"]
            finally:
                proc.stdin.close()
                proc.wait()
                timer.cancel()
        tools = {t["name"] for msg in replies for t in msg["result"].get("tools", [])}
        assert {"claim_task", "get_graph", "get_tree", "return_task"} <= tools, tools
        run(host, "uninstall", "--all", "--user-home", folder)
        print("PASS HTTP, desktop integrations, MCP stdio", len(tools))
    finally:
        run(exe, "--stop")
    assert not (home / "runtime.json").exists()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="AgentLink 测试 ") as folder:
        check(Path(folder))
