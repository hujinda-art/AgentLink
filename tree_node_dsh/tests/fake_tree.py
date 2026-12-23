"""In-process fake of the Tree session HTTP surface used by the adapter tests."""

from __future__ import annotations

import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tree_node_dsh.tree_api import TreeClient


class FakeTree:
    def __init__(self, *, buffered_results=0, overall_seconds=600.0, stage_seconds=90.0,
                 fail_claim=False):
        self.lock = threading.Lock()
        self.sessions = {}
        self.tasks = []
        self.results = []
        self.registrations = []
        self.runtime_calls = []
        self.presence_calls = []
        self.claims = 0
        self.buffered_results = buffered_results
        self.overall_seconds = overall_seconds
        self.stage_seconds = stage_seconds
        self.fail_claim = fail_claim
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def client(self, token=""):
        return TreeClient(self.url, token)

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    # -- fixtures ---------------------------------------------------------
    def add_task(self, *, task_id="task-1", attempt=1, stage=1, instruction="只读检查",
                 context="", remaining=None, stage_remaining=None):
        now = time.time()
        task = {
            "task_id": task_id, "parent_id": "parent-1", "attempt": attempt, "stage": stage,
            "deadline": now + (self.stage_seconds if stage_remaining is None else stage_remaining),
            "overall_deadline_at": now + (self.overall_seconds if remaining is None else remaining),
            "remaining_seconds": self.overall_seconds if remaining is None else remaining,
            "stage_remaining_seconds": self.stage_seconds if stage_remaining is None else stage_remaining,
            "instruction": instruction, "context": context,
        }
        with self.lock:
            self.tasks.append(task)
        return task

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def respond(self, status, body):
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def read_json(self):
                size = int(self.headers.get("Content-Length", "0"))
                return json.loads(self.rfile.read(size) or b"{}") if size else {}

            def token(self):
                scheme, _, value = self.headers.get("Authorization", "").partition(" ")
                return value.strip() if scheme.lower() == "bearer" else ""

            def session(self):
                with fake.lock:
                    for session_id, item in fake.sessions.items():
                        if item["token"] == self.token():
                            return session_id
                return None

            def do_GET(self):
                if self.path.rstrip("/") == "/health":
                    return self.respond(200, {"status": "ok"})
                self.respond(404, {"error": "not found"})

            def do_POST(self):
                path = self.path.rstrip("/")
                body = self.read_json()
                if path == "/sessions":
                    label = body.get("label") or ""
                    session_id, token = secrets.token_hex(8), secrets.token_urlsafe(16)
                    with fake.lock:
                        fake.sessions[session_id] = {"token": token, "label": label}
                        fake.registrations.append(label)
                    return self.respond(201, {"session_id": session_id, "token": token, "label": label})
                session_id = self.session()
                if session_id is None:
                    return self.respond(403, {"error": "会话凭据无效"})
                if path == "/sessions/runtime":
                    with fake.lock:
                        fake.runtime_calls.append({"session_id": session_id,
                                                   "backend": body.get("backend"),
                                                   "model_name": body.get("model_name")})
                    return self.respond(200, {"session_id": session_id})
                if path == "/sessions/presence":
                    with fake.lock:
                        fake.presence_calls.append((session_id, body.get("lease"), body.get("active")))
                    return self.respond(200, {"presence": {"status": "online", "expires_at": time.time() + 30}})
                if path == "/sessions/claim":
                    with fake.lock:
                        fake.claims += 1
                        if fake.fail_claim:
                            return self.respond(503, {"error": "claim unavailable"})
                        task = fake.tasks.pop(0) if fake.tasks else None
                    return self.respond(200, {"task": task})
                if path == "/sessions/result":
                    if body.get("status") not in ("completed", "failed", "declined", "needs_clarification"):
                        return self.respond(400, {"error": "未知的任务结果状态"})
                    with fake.lock:
                        fake.results.append(dict(body))
                        if fake.buffered_results > 0:
                            fake.buffered_results -= 1
                            return self.respond(200, {"task_id": body["task_id"], "status": "buffered",
                                                      "signal": "busy"})
                    return self.respond(200, {"task_id": body["task_id"], "status": body["status"]})
                if path == "/sessions/task-status":
                    with fake.lock:
                        last = next((item for item in reversed(fake.results)
                                     if item["task_id"] == body.get("task_id")), None)
                    return self.respond(200, {"task_id": body.get("task_id"),
                                              "status": last["status"] if last else "queued",
                                              "result": {"output": last["content"]} if last else None})
                self.respond(404, {"error": "not found"})

        return Handler
