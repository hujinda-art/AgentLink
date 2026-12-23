"""Local panel navigation and named host startup."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import re
import socket
import tempfile

from .instances import inspect_service, manage
from .profiles import ROOT, exclusive, panel_ports, profiles

# Captured before either host loads its own .env. A child reads its own settings.
_environment = dict(os.environ)
for key in ("AGENT_DB_PATH", "TREE_INSTANCE", "HOST", "PORT", "AGENTLINK_PORT", "TREE_RELEASE_ROOT"):
    _environment.pop(key, None)

ENDPOINT = "/tree-panel/api/instances"

ASSETS = {
    "/tree-panel/instances.js": ("instances.js", "text/javascript"),
    "/tree-panel/instances.css": ("instances.css", "text/css"),
}
TAGS = (b'<link rel="stylesheet" href="/tree-panel/instances.css">'
        b'<script defer src="/tree-panel/instances.js"></script>')


def inventory(port, *, release_root=None):
    configured = profiles(release=release_root)
    current = next((p.name for p in configured.values() if p.port == port), None)

    def describe(p):
        status = "current"
        if p.name != current:
            try:
                state = inspect_service(p, timeout=0.8)
                status = "online" if state else "offline"
            except (RuntimeError, OSError, ValueError, http.client.HTTPException):
                status = "unverified"
        return dict(name=p.name, port=p.port, release=p.release, status=status)

    with ThreadPoolExecutor(max_workers=8) as pool:
        items = list(pool.map(describe, configured.values()))
    return dict(current=current, instances=items, can_create=True)


def reserve(name, *, root=ROOT, release_root=None):
    if not isinstance(name, str) or not re.fullmatch(r"(dev|release)[a-z0-9_-]{1,24}", name):
        raise ValueError("实例名须以 dev 或 release 开头，后接 1 至 24 个小写字母、数字、短横线或下划线")
    directory = root / "data"
    with exclusive(directory / "panel-instances.lock"):
        hosts = profiles(root, release_root)
        if name in hosts:
            raise ValueError("该名称已登记，请选择其他名称或直接启动已有进程")
        base = hosts["release" if name.startswith("release") else "dev"]
        home = base.home / "data/instances" / name
        if home.exists() or home.is_symlink() or home.resolve() != home:
            raise ValueError("该实例目录已存在或被重定向，请换一个名称")
        used = {p.port for p in hosts.values()}
        for _ in range(32):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            if port not in used:
                break
        else:
            raise RuntimeError("没有可用端口")
        local = panel_ports(root)
        local[name] = port
        with tempfile.NamedTemporaryFile(dir=directory, delete=False, mode="w", encoding="utf8") as temp:
            json.dump(local, temp, indent=2)
        try:
            Path(temp.name).replace(directory / "panel-instances.json")
        finally:
            Path(temp.name).unlink(missing_ok=True)
        return profiles(root, release_root)[name]


def start_from_panel(handler, data, *, release_root=None):
    handler.panel_guard(write=True)
    if (handler.headers.get("Origin") != "http://" + handler.headers.get("Host", "")
            or handler.headers.get("X-Tree-Panel") != "instances"):
        raise PermissionError("请从当前本机面板启动进程")
    if data.get("action") in ("restart", "stop", "prepare-force", "force", "cancel"):
        target = profiles(release=release_root).get(data.get("name")) if isinstance(data.get("name"), str) else None
        if not target:
            raise ValueError("未知进程")
        return handler.lifecycle.request(handler.server, target, data)
    if set(data) != {"action", "name"} or not isinstance(data["name"], str):
        raise ValueError("请提供进程名称和操作")
    name = data["name"]
    try:
        hosts = profiles(release=release_root)
        base = hosts["release"].home
        if data["action"] == "create":
            target = reserve(name, release_root=base)
        elif data["action"] == "start" and name in hosts:
            target = hosts[name]
        else:
            raise ValueError("未知进程或操作")
    except (OSError, RuntimeError):
        return 409, {"error": "无法登记进程，请检查目录权限或稍后重试"}
    try:
        manage(target, "start", environment=_environment, release_root=base)
    except (OSError, ValueError, RuntimeError, http.client.HTTPException):
        return 409, {"error": f"{name} 已登记但启动未确认，请刷新状态，检查端口和启动日志后重试"}
    return 200, {"name": name, "port": target.port}


def restart_if_requested(control, release_root=None):
    # Both serve loops have returned and released the database and port locks.
    if control and control.restart:
        manage(control.restart, "start", environment=_environment, release_root=release_root)


def panel_file(handler, directory, filename, content_type):
    content = (directory / filename).read_bytes()
    if content_type == "text/html":
        content = content.replace(b"</head>", TAGS + b"</head>", 1)
    handler.send_response(200)
    handler.send_header("Content-Type", f"{content_type}; charset=utf-8")
    handler.send_header("Content-Length", str(len(content)))
    handler.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(content)


def serve_switch(handler, path, *, release_root=None):
    """Called after the host's normal loopback / Host checks."""
    if path == ENDPOINT + "/status":
        handler.respond(200, handler.lifecycle.status())
    elif path == ENDPOINT:
        try:
            data = inventory(handler.server.server_port, release_root=release_root)
            data["control"] = handler.lifecycle.status()
        except (OSError, ValueError):
            handler.respond(503, {"error": "无法读取进程清单，请检查实例配置"})
        else:
            handler.respond(200, data)
    elif path in ASSETS:
        panel_file(handler, Path(__file__).with_name("panel"), *ASSETS[path])
    else:
        return False
    return True
