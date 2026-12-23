"""ACP (Agent Client Protocol) stdio client for the DeepSeek Harness.

The DSH CLI serves the standard ACP v1 surface from ``dsh --profile acp``:
``initialize``, ``session/new``, ``session/resume``, ``session/set_config_option``,
``session/prompt``, ``session/cancel`` and ``session/close``.  This module keeps
one long-lived server process and one persistent DSH session, so every Tree task
continues the same conversation and a restart resumes the saved session.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass

LOG = logging.getLogger("tree_node_dsh.acp")

PROTOCOL_VERSION = 1


class AcpError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data or {}


class AcpTimeout(AcpError):
    def __init__(self, message, *, partial=""):
        super().__init__("timeout", message)
        self.partial = partial


class AcpSessionBusy(AcpError):
    pass


@dataclass
class PromptResult:
    text: str
    stop_reason: str


class AcpClient:
    def __init__(self, command, *, profile="acp", cwd=None, extra_args=(), model=None,
                 reasoning_effort=None, session_id=None, permission="allow",
                 startup_timeout=90.0, require_existing_session=False):
        self.command = command
        self.profile = profile
        self.cwd = cwd or os.getcwd()
        self.extra_args = list(extra_args)
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.session_id = session_id
        self.require_existing_session = require_existing_session
        self.permission = permission
        self.startup_timeout = startup_timeout

        self._proc = None
        self._initialized = False
        self._session_open = False
        self._seq = 0
        self._responses = {}
        self._updates = queue.Queue()
        self._cond = threading.Condition()
        self._write_lock = threading.Lock()
        self._dead = threading.Event()
        self._stderr_tail = deque(maxlen=40)
        self._readers = []
        self._restart_needed = False

    # -- process lifecycle ------------------------------------------------
    def _env(self):
        env = dict(os.environ)
        name = os.path.basename(self.command).lower()
        if name == "deepseek harness.exe":
            env["ELECTRON_RUN_AS_NODE"] = "1"
        return env

    def _spawn(self):
        argv = [self.command, *self.extra_args, "--profile", self.profile]
        common = dict(cwd=self.cwd, env=self._env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                      stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1)
        if self.command.lower().endswith((".cmd", ".bat")):
            line = f'"{self.command}" {subprocess.list2cmdline(argv[1:])}'
            LOG.info("启动 DSH ACP：%s", line)
            proc = subprocess.Popen(line, shell=True, **common)
        else:
            LOG.info("启动 DSH ACP：%s", " ".join(argv))
            proc = subprocess.Popen(argv, **common)
        self._proc = proc
        self._initialized = False
        self._session_open = False
        self._restart_needed = False
        self._dead.clear()
        self._responses.clear()
        self._drain_updates()
        self._readers = [
            threading.Thread(target=self._read_stdout, name="acp-stdout", daemon=True),
            threading.Thread(target=self._read_stderr, name="acp-stderr", daemon=True),
        ]
        for thread in self._readers:
            thread.start()

    def _read_stdout(self):
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                LOG.debug("ACP 非协议输出：%s", line[:300])
                continue
            if "method" in message and "id" in message:
                self._answer_server_request(message)
            elif "id" in message:
                with self._cond:
                    self._responses[message["id"]] = message
                    self._cond.notify_all()
            else:
                self._updates.put(message)
        self._mark_dead()

    def _read_stderr(self):
        proc = self._proc
        assert proc is not None and proc.stderr is not None
        for line in proc.stderr:
            text = line.rstrip()
            if not text:
                continue
            self._stderr_tail.append(text)
            LOG.debug("dsh stderr: %s", text[:500])

    def _mark_dead(self):
        with self._cond:
            self._dead.set()
            self._cond.notify_all()

    def _answer_server_request(self, message):
        method = message.get("method")
        if method == "session/request_permission":
            params = message.get("params") or {}
            options = params.get("options") or []
            allowed = [option for option in options if option.get("kind") in ("allow_once", "allow_always")]
            chosen = (allowed or options or [None])[0]
            if chosen is None or self.permission != "allow":
                result = {"outcome": {"outcome": "cancelled"}}
            else:
                result = {"outcome": {"outcome": "selected", "optionId": chosen["optionId"]}}
            tool = (params.get("toolCall") or {}).get("title") or (params.get("toolCall") or {}).get("toolName")
            LOG.info("工具审批：%s -> %s", tool or "未命名工具",
                     "允许" if result["outcome"]["outcome"] == "selected" else "拒绝")
            self._write({"jsonrpc": "2.0", "id": message["id"], "result": result})
            return
        LOG.warning("未处理的 ACP 服务端请求：%s", method)
        self._write({"jsonrpc": "2.0", "id": message["id"],
                     "error": {"code": -32601, "message": f"unsupported method: {method}"}})

    def _write(self, message):
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise AcpError("closed", "DSH ACP 进程不可用")
        data = json.dumps(message, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                self._mark_dead()
                raise AcpError("closed", f"写入 DSH ACP 失败：{exc}") from exc

    def _request(self, method, params, timeout):
        with self._cond:
            if self._dead.is_set():
                raise AcpError("closed", "DSH ACP 进程已退出")
            self._seq += 1
            request_id = self._seq
        self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        return request_id

    def _wait(self, request_id, timeout):
        with self._cond:
            deadline = time.monotonic() + timeout
            while True:
                if request_id in self._responses:
                    return self._responses.pop(request_id)
                if self._dead.is_set():
                    raise AcpError("closed", "DSH ACP 进程已退出")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AcpTimeout(f"等待 ACP 响应超时（{timeout:.0f}s）")
                self._cond.wait(min(remaining, 0.5))

    def call(self, method, params, timeout=60.0):
        response = self._wait(self._request(method, params, timeout), timeout)
        if "error" in response:
            error = response["error"] or {}
            data = error.get("data") or {}
            detail = data.get("details") if isinstance(data, dict) else None
            raise AcpError(error.get("code", -32603), error.get("message") or "ACP 调用失败",
                           {"details": detail, "raw": data})
        return response.get("result") or {}

    def notify(self, method, params):
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def _drain_updates(self):
        while True:
            try:
                self._updates.get_nowait()
            except queue.Empty:
                return

    # -- sessions ---------------------------------------------------------
    def _apply_model(self, config_options):
        options = {option.get("id"): option for option in (config_options or [])}
        model = options.get("model")
        if not model:
            return
        if self.model:
            provider, _, name = self.model.partition("/")
            desired = json.dumps([provider, name], ensure_ascii=False, separators=(",", ":"))
            if model.get("currentValue") != desired:
                for attempt in (1, 2):
                    try:
                        self.call("session/set_config_option", {
                            "sessionId": self.session_id, "configId": "model", "value": desired,
                        })
                        LOG.info("会话模型已切换为 %s", self.model)
                        break
                    except AcpError as exc:
                        if attempt == 1:
                            # The provider catalog is fetched at startup; retry once before giving up.
                            time.sleep(1.5)
                            continue
                        LOG.warning("无法切换到模型 %s（%s），沿用默认 %s",
                                    self.model, exc.message, model.get("currentValue"))
        if self.reasoning_effort and "reasoning_effort" in options:
            try:
                self.call("session/set_config_option", {
                    "sessionId": self.session_id, "configId": "reasoning_effort",
                    "value": self.reasoning_effort,
                })
            except AcpError as exc:
                LOG.warning("设置 reasoning_effort 失败：%s", exc.message)

    def _open_session(self):
        if self.session_id:
            try:
                result = self.call("session/resume", {
                    "sessionId": self.session_id, "cwd": self.cwd, "mcpServers": [],
                }, timeout=90)
                self._apply_model(result.get("configOptions"))
                LOG.info("已恢复 DSH 会话 %s", self.session_id)
                return
            except AcpError as exc:
                detail = (exc.data or {}).get("details") or ""
                if self.require_existing_session:
                    message = str(detail or exc.message)
                    busy = "active write handle" in message.lower() or "session/writer-held" in str(exc.data)
                    error = AcpSessionBusy if busy else AcpError
                    raise error(exc.code, f"无法恢复指定的 DSH 原会话：{message}") from exc
                LOG.warning("无法恢复 DSH 会话 %s（%s），改为新建会话", self.session_id, detail or exc.message)
                self.session_id = None
        if self.require_existing_session:
            raise AcpError("session", "缺少指定的 DSH 原会话 ID")
        result = self.call("session/new", {"cwd": self.cwd, "mcpServers": []}, timeout=90)
        self.session_id = result.get("sessionId")
        if not self.session_id:
            raise AcpError("protocol", "session/new 未返回 sessionId")
        self._apply_model(result.get("configOptions"))
        LOG.info("已创建 DSH 会话 %s", self.session_id)

    def _start(self):
        self._spawn()
        self.call("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": {},
            "clientInfo": {"name": "tree-node-dsh", "version": "1.0"},
        }, timeout=self.startup_timeout)
        self._initialized = True
        LOG.info("DSH ACP 已初始化")

    def ensure(self):
        if self._proc is None or self._proc.poll() is not None:
            if self._proc is not None:
                tail = " | ".join(self._stderr_tail)[-600:]
                LOG.warning("DSH ACP 进程已退出%s", f"：{tail}" if tail else "")
                self._kill()
            self._start()
        if self._restart_needed:
            self._kill()
            self._start()
            self._restart_needed = False
        if not self._session_open:
            try:
                self._open_session()
            except AcpSessionBusy:
                raise
            except AcpError:
                self._kill()
                raise
            self._session_open = True

    @property
    def opened_session_id(self):
        return self.session_id if self._session_open else None

    # -- prompting --------------------------------------------------------
    def prompt(self, text, timeout):
        self.ensure()
        self._drain_updates()
        request_id = self._request("session/prompt", {
            "sessionId": self.session_id,
            "prompt": [{"type": "text", "text": text}],
        }, timeout)
        try:
            response = self._wait(request_id, timeout)
        except AcpTimeout:
            partial = self._collect_text()
            LOG.warning("DSH 阶段超时（%.0fs），请求取消", timeout)
            try:
                self.notify("session/cancel", {"sessionId": self.session_id})
            except AcpError:
                pass
            try:
                self._wait(request_id, 5.0)
            except AcpError:
                self._restart_needed = True
            raise AcpTimeout(f"DSH 执行超过 {timeout:.0f}s", partial=partial) from None
        if "error" in response:
            error = response["error"] or {}
            data = error.get("data") or {}
            detail = (data.get("details") if isinstance(data, dict) else None) or ""
            raise AcpError(error.get("code", -32603),
                           f"{error.get('message') or 'DSH 回合失败'}{('：' + str(detail)) if detail else ''}")
        result = response.get("result") or {}
        return PromptResult(text=self._collect_text(), stop_reason=result.get("stopReason") or "unknown")

    def _collect_text(self):
        chunks = []
        while True:
            try:
                message = self._updates.get_nowait()
            except queue.Empty:
                break
            params = message.get("params") or {}
            update = params.get("update") or {}
            if update.get("sessionUpdate") != "agent_message_chunk":
                continue
            content = update.get("content") or {}
            if content.get("type") == "text":
                chunks.append(content.get("text") or "")
        return "".join(chunks)

    # -- shutdown ---------------------------------------------------------
    def release_session(self):
        """Release an idle desktop conversation while keeping its configured ID."""
        if not self.opened_session_id:
            return
        try:
            self.call("session/close", {"sessionId": self.session_id}, timeout=2)
        except AcpError as exc:
            LOG.warning("卸载原 DSH 会话失败，关闭 ACP 进程：%s", exc)
            self._kill()
        finally:
            self._session_open = False

    def _kill(self):
        proc, self._proc = self._proc, None
        if proc is None:
            return
        self._mark_dead()
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            else:
                proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                LOG.error("DSH ACP 进程未能退出：pid=%s", proc.pid)

    def close(self):
        if self._proc is not None and self._proc.poll() is None and self.opened_session_id:
            try:
                self.call("session/close", {"sessionId": self.session_id}, timeout=15)
                LOG.info("已关闭 DSH 会话 %s", self.session_id)
            except AcpError as exc:
                LOG.warning("关闭 DSH 会话失败：%s", exc)
            self.session_id = None
        self._kill()
