"""Local release instances. Only the host chooses paths and process arguments."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from types import SimpleNamespace

from agentlink import service
from .config import HOME, FLEET, database

ENDPOINT = "/tree-panel/api/instances"
MANIFEST = FLEET / "data/release-instances.json"
NAME = "release" if HOME == FLEET else HOME.name
ENV = os.environ.copy()
LINK = FLEET / "data/development-root.txt"


def development(root, action="list", name=""):
    # Only a local CLI command may select the interpreter and checkout.
    python = root / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
    if not root.is_absolute() or not python.is_file() or not (root/"agent_harness/release_bridge.py").is_file():
        raise ValueError("请更新开发版并在其根目录创建 .venv，然后重新执行 link-dev")
    env = {k: v for k, v in ENV.items() if k in {
        "PATH", "Path", "SYSTEMROOT", "SystemRoot", "WINDIR", "USERPROFILE", "HOME",
        "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "TEMP", "TMP", "TMPDIR", "COMSPEC",
        "CODEX_HOME", "DSH_HOME", "XDG_CONFIG_HOME", "LANG", "PATHEXT", "ProgramFiles",
    }}
    env.update(AGENTLINK_HOME=str(FLEET), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    if not getattr(sys, "frozen", False):
        env["AGENTLINK_PYTHON"] = sys.executable
    try:
        result = subprocess.run([str(python), "-m", "agent_harness.release_bridge", action, name],
                                cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                timeout=8 if action == "list" else 35, check=True)
        payload = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError("开发版启动器不可用，请检查虚拟环境、进程清单和启动日志") from exc
    if "error" in payload:
        raise ValueError(payload["error"])
    return payload


def link_dev(root):
    if root is None:
        LINK.unlink(missing_ok=True)
        return
    root = root.expanduser().resolve()
    development(root)
    LINK.parent.mkdir(parents=True, exist_ok=True)
    with service.exclusive(LINK.with_suffix(".lock")):
        tmp = LINK.with_suffix(".tmp")
        tmp.write_text(str(root), encoding="utf8")
        tmp.replace(LINK)


def dev_root():
    if not LINK.is_file():
        raise ValueError("请先在发行版目录运行 python -m agentlink link-dev <开发版目录>")
    return Path(LINK.read_text(encoding="utf8"))


def registry():
    if not MANIFEST.exists():
        return {}
    data = json.loads(MANIFEST.read_text(encoding="utf8"))
    if not isinstance(data, dict) or any(
        not re.fullmatch(r"release[a-z0-9_-]{1,24}", k) or type(v) is not int or not 1024 <= v <= 65535
        for k, v in data.items()
    ) or len(set(data.values())) != len(data):
        raise ValueError("实例清单无效")
    return data


def directory(name):
    path = FLEET if name == "release" else FLEET / "data/instances" / name
    if path.resolve() != path:
        raise ValueError("实例目录不可重定向")
    return path


def live_port(name):
    try:
        record = json.loads((directory(name)/"runtime.json").read_text(encoding="utf8"))
        port = record["port"]
        if record.get("service") != "agentlink" or type(port) is not int or not 1 <= port <= 65535:
            return None
        conn = HTTPConnection("127.0.0.1", port, timeout=0.8)
        try:
            conn.request("GET", "/health")
            with conn.getresponse() as response:
                if response.status == 200 and json.loads(response.read(8192)) == record:
                    return port
        finally:
            conn.close()
    except (TypeError, KeyError, OSError, HTTPException, ValueError):
        pass
    return None


def inventory(handler):
    def describe(item):
        name, default = item
        current = name == NAME
        port = handler.server.server_port if current else live_port(name)
        status = "current" if current else "online" if port else "offline"
        return dict(name=name, port=port or default, release=True, status=status)
    try:
        hosts = {"release": 18765, **registry()}
    except (OSError, ValueError):
        hosts = {NAME: handler.server.server_port}
    with ThreadPoolExecutor(max_workers=6) as pool:
        items = list(pool.map(describe, hosts.items()))
    error = ""
    try:
        extra = development(dev_root())["instances"]
        items.extend(item for item in extra if item["name"] not in hosts)
    except (ValueError, OSError) as exc:
        error = str(exc)
    return dict(current=NAME, instances=items, dev_error=error,
                can_create=True, control=handler.lifecycle.status())


def reserve(name, extra=()):
    if not re.fullmatch(r"release[a-z0-9_-]{1,24}", name):
        raise ValueError("请使用 release 前缀及 1 至 24 个小写字母、数字、短横线或下划线")
    with service.exclusive(MANIFEST.with_suffix(".lock")):
        entries = registry()
        if name in entries or name in {i["name"] for i in extra} or directory(name).exists():
            raise ValueError("名称已使用，请从启动菜单选择离线实例")
        for _ in range(32):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            if port not in entries.values() and port not in {i["port"] for i in extra} and port != 18765:
                break
        else:
            raise ValueError("无法分配端口")
        entries[name] = port
        tmp = MANIFEST.with_suffix(".tmp")
        tmp.write_text(json.dumps(entries, indent=2), encoding="utf8")
        tmp.replace(MANIFEST)


def operate(handler, data):
    headers = handler.headers
    if headers.get("Origin") != "http://" + headers.get("Host", "") or headers.get("X-Tree-Panel") != "instances":
        raise PermissionError("请在本机面板操作")
    name, action = data.get("name"), data.get("action")
    if not isinstance(name, str):
        raise ValueError("缺少进程名")
    if action not in ("start", "create"):
        if name != NAME:
            return 409, {"error": "只能控制当前进程"}
        target = SimpleNamespace(port=handler.server.server_port, database=database())
        return handler.lifecycle.request(handler.server, target, data)
    try:
        if set(data) != {"action", "name"} or not re.fullmatch(r"(dev|release)[a-z0-9_-]{0,24}", name):
            raise ValueError("无效的进程名称或参数")
        if name.startswith("dev") or (action == "start" and name != "release" and name not in registry()):
            return 200, development(dev_root(), action, name)
        if action == "create":
            extra = []
            if LINK.is_file():
                try:
                    extra = development(dev_root())["instances"]
                except (ValueError, OSError):
                    # A moved development checkout must not disable release creation.
                    pass
            reserve(name, extra)
        hosts = registry()
        if name != "release" and name not in hosts:
            raise ValueError("未知实例")
        port = live_port(name)
        if not port:
            env = dict(ENV, AGENTLINK_FLEET=str(FLEET), AGENTLINK_HOME=str(directory(name)))
            for key in ("AGENT_DB_PATH", "AGENTLINK_PORT", "AGENT_MCP_SESSION_TOKEN"):
                env.pop(key, None)
            args = [sys.executable, "-m", "agentlink", "start"]
            if name != "release":
                args.extend(["--port", str(hosts[name])])
                env["AGENT_DB_PATH"] = "data/harness.db"
            subprocess.run(args, env=env, cwd=FLEET, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                           check=True, timeout=30)
            port = live_port(name)
        if port:
            return 200, dict(name=name, port=port)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    return 409, {"error": "启动未确认，请刷新列表并检查端口及日志"}
