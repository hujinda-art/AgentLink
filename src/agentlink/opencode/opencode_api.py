"""Tiny client for the local OpenCode HTTP API.

OpenCode Desktop starts ``opencode-cli serve --service`` and registers the
loopback endpoint, password and pid in ``~/.local/state/opencode/service.json``.
The adapter uses that same registration, so it talks to the server that owns the
original desktop window rather than starting a second instance.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

DEFAULT_TIMEOUT = 30.0


class OpenCodeAPIError(Exception):
    def __init__(self, status, message, payload=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.payload = payload or {}


def service_file_candidates(explicit=None):
    if explicit:
        yield Path(explicit)
        return
    env = os.getenv("OPENCODE_SERVICE_FILE")
    if env:
        yield Path(env)
    state = os.getenv("OPENCODE_STATE_DIR")
    if state:
        yield Path(state) / "service.json"
    yield Path.home() / ".local" / "state" / "opencode" / "service.json"
    yield Path.home() / ".config" / "opencode" / "service.json"


def discover_service(explicit=None):
    """Return the first readable service registration, or ``None``."""
    for path in service_file_candidates(explicit):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, NotADirectoryError, ValueError):
            continue
        if isinstance(data, dict) and data.get("password"):
            return {"path": str(path), **data}
    return None


class OpenCodeClient:
    def __init__(self, base_url, password, *, timeout=DEFAULT_TIMEOUT, pid=None, version=None):
        if not str(base_url).startswith(("http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
            raise ValueError("OpenCode 服务地址必须是本机回环地址")
        self.base_url = base_url.rstrip("/")
        self.password = password
        self.timeout = timeout
        self.pid = pid
        self.version = version
        self._auth = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
        self._opener = build_opener(ProxyHandler({}))

    @classmethod
    def from_service(cls, service):
        if not service:
            raise ValueError("没有找到 OpenCode 本机服务登记文件")
        return cls(service["url"], service["password"], pid=service.get("pid"),
                   version=service.get("version"))

    def request(self, method, path, body=None, *, location=None, timeout=None, headers=None):
        url = self.base_url + path
        if location:
            separator = "&" if "?" in url else "?"
            url += separator + "location%5Bdirectory%5D=" + quote(str(location), safe="")
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        request_headers = {"Accept": "application/json", "Authorization": self._auth}
        if data is not None:
            request_headers["Content-Type"] = "application/json; charset=utf-8"
        if headers:
            request_headers.update(headers)
        request = Request(url, data=data, headers=request_headers, method=method)
        try:
            with self._opener.open(request, timeout=timeout or self.timeout) as response:
                raw = response.read()
                return json.loads(raw) if raw else {}
        except HTTPError as exc:
            with exc:
                try:
                    payload = json.loads(exc.read() or b"{}")
                except ValueError:
                    payload = {}
            message = payload.get("message") or payload.get("error") if isinstance(payload, dict) else None
            raise OpenCodeAPIError(exc.code, message or f"HTTP {exc.code}", payload) from exc
        except (URLError, OSError) as exc:
            raise OpenCodeAPIError(0, f"无法连接 OpenCode：{exc}") from exc
        except ValueError as exc:
            raise OpenCodeAPIError(0, f"OpenCode 返回了非 JSON 响应：{exc}") from exc

    def info(self):
        return self.request("GET", "/api/info")

    def list_sessions(self, *, limit=30):
        query = f"?limit={int(limit)}&order=desc"
        return self.request("GET", "/api/session" + query).get("data", [])

    def get_session(self, session_id, *, timeout=None):
        return self.request("GET", f"/api/session/{quote(session_id, safe='')}", timeout=timeout).get("data")

    def tree_plugin_active(self, workspace):
        plugins = self.request("GET", "/api/plugin", location=workspace, timeout=10).get("data", [])
        return any(item.get("id") == "tree-opencode-node" and item.get("state", {}).get("status") == "active"
                   for item in plugins)

    def messages(self, session_id, *, location=None, limit=50):
        path = f"/api/session/{quote(session_id, safe='')}/message?limit={int(limit)}"
        return self.request("GET", path, location=location).get("data", [])

    def prompt(self, session_id, text, *, delivery="queue", location=None, message_id=None, metadata=None):
        body = {"text": text, "delivery": delivery}
        if message_id:
            body["id"] = message_id
        if metadata is not None:
            body["metadata"] = metadata
        path = f"/api/session/{quote(session_id, safe='')}/prompt"
        return self.request("POST", path, body, location=location).get("data")
