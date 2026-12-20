"""Only the bundled integration is executable. A manifest never supplies paths."""
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from threading import Event, Thread

from agentlink import integrations
from agentlink.host.config import HOME
from agentlink.service import exclusive
from .alap_core import manifest_for, load_config
from .alap_adapter import Adapter
from .alap_history import supervise


def locate():
    root = Path(os.getenv("MINIMAX_HOME") or Path.home()/".minimax").expanduser().resolve()
    if not (root/"v2/sqlite/runtime-state.sqlite").is_file():
        raise ValueError("未找到 MiniMax Code 历史索引，请先打开客户端并建立会话，再导入声明")
    return root


def encode(doc):
    return (json.dumps(doc, ensure_ascii=False, indent=2)+"\n").encode()


def plan(root):
    changes = []
    for name in ("tree", "graph", "hybrid"):
        rel = Path(name+"-session-collaboration")/"SKILL.md"
        target = root/"skills"/rel
        desired = (Path(__file__).resolve().parents[1]/"skills"/rel).read_bytes()
        current = integrations.read(target)
        if current is not None and current.replace(b"\r\n", b"\n") != desired.replace(b"\r\n", b"\n"):
            raise ValueError(f"发现自定义 Skill，已保留，请检查 {target}")
        if current is None:
            changes.append((target, None, desired))
    args = ["-I", "-X", "utf8", "-m", "agentlink.mcode."]
    for file in ("mcp.json", "hooks.json"):
        path = root/file
        before = integrations.read(path)
        try:
            doc = json.loads(before if before is not None else b"{}")
            if file == "mcp.json":
                entry = doc.setdefault("mcpServers", {}).setdefault("agentlink-alap", {})
                if entry and not any(str(a).endswith(("alap_mcp_server.py", "agentlink.mcode.alap_mcp_server"))
                                     for a in entry.get("args", [])):
                    raise ValueError("同名 MCP 已被其他配置使用")
                entry.update(type="stdio", enabled=True, configured=True, builtin=False, timeout=30000,
                             command=sys.executable, args=args[:-1]+[args[-1]+"alap_mcp_server"])
            else:
                if not doc.setdefault("enabled", True):
                    raise ValueError("MiniMax 已禁用全局 Hooks，请先在客户端开启")
                groups = doc.setdefault("hooks", {}).setdefault("Stop", [])
                label = "AgentLink ALAP task delivery"
                entry = next((h for g in groups for h in g.get("hooks", []) if h.get("name")==label), None)
                if entry is None:
                    entry = {"name":label}
                    groups.append({"hooks":[entry]})
                cmd = subprocess.list2cmdline([sys.executable, *args[:-1], args[-1]+"alap_bridge"])
                entry.update(type="command", command=cmd, commandWindows=cmd, timeout=8)
            if before is None or json.loads(before) != doc:
                if before is not None:
                    backup = HOME/"integrations"/"mcode-backup"/file
                    if not backup.exists():
                        changes.append((backup, None, before))
                changes.append((path, before, encode(doc)))
        except (TypeError, AttributeError, json.JSONDecodeError) as exc:
            raise ValueError(f"无法安全合并 {path}，已保留原文件") from exc
    return changes


def install(manifest):
    if manifest.model_dump() != manifest_for({}):
        raise ValueError("MiniMax 声明与内置适配器版本或能力不匹配")
    try:
        with exclusive(HOME/"integrations.lock"):
            integrations.apply(plan(locate()))
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"MiniMax 配置失败，{exc}") from exc


class Manager:
    def __init__(self):
        self.stop = Event()
        self.thread = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop = Event()
        self.thread = Thread(target=self.run, args=(self.stop,), name="MiniMax-ALAP", daemon=True)
        self.thread.start()

    @staticmethod
    def run(stop):
        while not stop.is_set():
            try:
                config = load_config()
                config["history_db"] = str(locate()/"v2/sqlite/runtime-state.sqlite")
                supervise(config, Adapter, stop)
            except Exception:
                logging.exception("MiniMax adapter stopped unexpectedly")
            stop.wait(5)

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(3)
