"""Minimal client for the Tree session HTTP API used by the DSH sub-node adapter.

Only the endpoints required by a child node are wrapped here.  The module keeps
no policy of its own: it speaks the documented HTTP surface and raises
``TreeAPIError`` for anything the server rejects.
"""

from __future__ import annotations

import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

DEFAULT_TIMEOUT = 15.0


class TreeAPIError(Exception):
    """A non-2xx response, or a transport failure, from the Tree server."""

    def __init__(self, status, message, payload=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.payload = payload or {}

    @property
    def transient(self):
        """True when retrying the same request may succeed later."""
        return self.status == 0 or self.status in (408, 425, 429) or self.status >= 500


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TreeClient:
    def __init__(self, base_url="http://127.0.0.1:18765", token="", *, timeout=DEFAULT_TIMEOUT):
        parsed = urlparse(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("base_url 必须是 http(s) 地址")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    # -- low level -------------------------------------------------------
    def request(self, method, path, body=None, *, token=None, timeout=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        credential = self.token if token is None else token
        if credential:
            headers["Authorization"] = "Bearer " + credential
        request = Request(self.base_url + path, data=data, headers=headers, method=method)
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
            message = payload.get("error") if isinstance(payload, dict) else None
            raise TreeAPIError(exc.code, message or f"HTTP {exc.code}", payload) from exc
        except (URLError, OSError) as exc:
            raise TreeAPIError(0, f"无法连接 Tree 服务：{exc}", None) from exc
        except ValueError as exc:
            raise TreeAPIError(0, f"Tree 返回了非 JSON 响应：{exc}", None) from exc

    # -- child-node surface ----------------------------------------------
    def register(self, label):
        return self.request("POST", "/sessions", {"label": label})

    def configure_runtime(self, backend, model_name="", *, discoverable=None, knowledge_bases=None, conversation=None):
        payload = {
            "backend": backend,
            "model_name": model_name,
            "discoverable": discoverable,
            "knowledge_bases": knowledge_bases or [],
        }
        if conversation is not None:
            payload["conversation"] = conversation
        return self.request("POST", "/sessions/runtime", payload)

    def presence(self, lease, active):
        return self.request("POST", "/sessions/presence", {"lease": lease, "active": active}, timeout=5)

    def claim(self, expected=None):
        return self.request("POST", "/sessions/claim", {"expected": expected} if expected else {})

    def has_queued_work(self):
        return self.request("GET", "/sessions/inbox").get("has_queued_work", False)

    def note_waiting_for_session(self):
        return self.request("POST", "/sessions/claim/wait-dsh", {})

    def result(self, task_id, attempt, stage, status, content):
        return self.request("POST", "/sessions/result", {
            "task_id": task_id, "attempt": attempt, "stage": stage,
            "status": status, "content": content,
        })

    def result_slot(self, task_id, attempt, stage):
        return self.request("POST", "/sessions/result-slot", {
            "task_id": task_id, "attempt": attempt, "stage": stage,
        })

    def task_status(self, task_id):
        return self.request("POST", "/sessions/task-status", {"task_id": task_id})

    def health(self):
        return self.request("GET", "/health")
