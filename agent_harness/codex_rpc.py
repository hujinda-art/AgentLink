"""JSON-RPC connection to a Codex App Server, started on first use."""

import json
import os
import shutil
import subprocess
from queue import Empty, Queue
from threading import Lock, Thread
from time import monotonic


class CodexError(RuntimeError):
    def __init__(self, message, *, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


class CodexRPC:
    def __init__(self, project, *, command=None):
        self.project = str(project)
        self.command = command
        self.generation = 0
        self._lock = Lock()
        self._process = None
        self._responses = None
        self._next_id = 0

    @staticmethod
    def _read(process, responses):
        try:
            for line in process.stdout:
                try:
                    response = json.loads(line)
                except ValueError:
                    continue
                if isinstance(response, dict) and "id" in response and ("result" in response or "error" in response):
                    responses.put(response)
        except (OSError, ValueError):
            pass
        finally:
            responses.put(None)

    def _write(self, value):
        try:
            self._process.stdin.write(json.dumps(value, ensure_ascii=False) + "\n")
            self._process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise CodexError("Codex App Server 连接已断开", uncertain=True) from exc

    def _request(self, method, params, timeout):
        self._next_id += 1
        request_id = self._next_id
        self._write({"id": request_id, "method": method, "params": params})
        deadline = monotonic() + timeout
        while True:
            try:
                response = self._responses.get(timeout=max(0, deadline - monotonic()))
            except Empty as exc:
                raise CodexError(f"Codex 未及时响应 {method}", uncertain=True) from exc
            if response is None:
                raise CodexError("Codex App Server 已退出", uncertain=True)
            if response.get("id") == request_id:
                break
        if "error" in response:
            raise CodexError(response["error"].get("message", f"Codex 拒绝了 {method}"))
        return response["result"]

    def _ensure_connection(self):
        if self._process is not None and self._process.poll() is None:
            return
        if self._process is not None:
            self._stop()
        binary = shutil.which("codex.cmd" if os.name == "nt" else "codex")
        if self.command is None and not binary:
            raise CodexError("系统未找到 Codex CLI")
        command = self.command or [binary, "app-server", "-c", "thread_unload_delay_secs=1", "--listen", "stdio://"]
        try:
            self._process = subprocess.Popen(
                command, cwd=self.project, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except OSError as exc:
            raise CodexError(f"无法启动 Codex App Server：{exc.strerror}") from exc
        self._responses = Queue()
        Thread(target=self._read, args=(self._process, self._responses), daemon=True).start()
        try:
            self._request("initialize", {
                "clientInfo": {"name": "tree-panel", "version": "1.0"},
                "capabilities": {"experimentalApi": True},
            }, 12)
            self._write({"method": "initialized"})
        except CodexError:
            self._stop()
            raise
        self.generation += 1

    def call(self, method, params, *, timeout=15):
        with self._lock:
            self._ensure_connection()
            return self._request(method, params, timeout)

    def _stop(self):
        process, self._process = self._process, None
        if process is None:
            return
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        process.stdout.close()

    def close(self):
        with self._lock:
            self._stop()
