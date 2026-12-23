"""Coordinate panel operations inside the host that owns the database."""
from contextlib import closing
from pathlib import Path
import secrets
import sqlite3
from threading import Lock, Thread
from time import monotonic, sleep
from urllib.parse import urlparse

from .session_protocol import ACTIVE_STATUSES


class Lifecycle:
    def __init__(self, database):
        self.database = Path(database).resolve()
        self.lock = Lock()
        self.generation = secrets.token_hex(16)
        self.writes = 0
        self.pending = None
        self.closing = False
        self.remaining = None
        self.challenge = None
        self.restart = None

    def status(self):
        with self.lock:
            return dict(generation=self.generation, pending=self.pending,
                        closing=self.closing, remaining=self.remaining)

    def request(self, server, target, data):
        action = data.get("action")
        with self.lock:
            if (target.port != server.server_port or target.database != self.database
                    or data.get("generation") != self.generation or self.closing):
                return 409, {"error": "进程已变化或正在关闭，请刷新面板"}
            if action == "prepare-force":
                token = secrets.token_urlsafe()
                self.challenge = (token, monotonic() + 60)
                return 200, {"confirmation": token}
            if action == "cancel":
                self.pending = self.challenge = self.remaining = None
                return 200, {}
            if action == "force":
                challenge, self.challenge = self.challenge, None
                if not challenge or challenge[1] < monotonic() or data.get("confirmation") != challenge[0]:
                    return 409, {"error": "强制重启需重新确认"}
            elif action not in ("restart", "stop"):
                raise ValueError("未知进程操作")
            elif self.pending:
                return 409, {"error": "已有待执行的进程操作"}
            if not self.pending:
                Thread(target=self._wait, args=(server, target), daemon=True).start()
            self.pending = action
        return 202, self.status()

    def count(self):
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
            return db.execute(f"""SELECT
                (SELECT COUNT(*) FROM agent_tasks WHERE status IN {ACTIVE_STATUSES}) +
                (SELECT COUNT(*) FROM conversations WHERE status='running')""").fetchone()[0]

    def _wait(self, server, target):
        while True:
            sleep(.4)
            with self.lock:
                if not self.pending or self.closing:
                    return
                if self.pending != "force":
                    if self.writes:
                        continue
                    try:
                        self.remaining = self.count()
                    except sqlite3.Error:
                        self.remaining = None
                        continue
                    if self.remaining:
                        continue
                self.closing = True
                if self.pending != "stop":
                    self.restart = target
                break
        server.shutdown()


def controlled_handler(base, database):
    class Handler(base):
        lifecycle = Lifecycle(database)

        def session_post(self, path, data):
            if self.lifecycle.pending and not data.get("upstream") and path in (
                "/sessions/delegate", "/sessions/delegate-many", "/sessions/dispatch-task",
                "/sessions/graph/request"
            ):
                return 409, {"error": "正在等待任务完成，已暂停新委托"}
            return super().session_post(path, data)

        def do_POST(self):
            control = self.lifecycle
            path = urlparse(self.path).path.rstrip("/")
            if path == "/sessions/wait-events":
                return super().do_POST()
            with control.lock:
                if control.closing:
                    return self.respond(503, {"error": "进程正在关闭"})
                if control.pending and path in (
                    "/ask", "/tree-panel/api/tasks", "/tree-panel/api/root-message",
                    "/tree-panel/api/session-message"
                ):
                    return self.respond(409, {"error": "正在等待任务完成，已暂停新请求"})
                control.writes += 1
            try:
                return super().do_POST()
            finally:
                with control.lock:
                    control.writes -= 1
    return Handler
