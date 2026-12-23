"""Launch a local DeepSeek worker from an existing, authenticated state file."""

import json
import os
import subprocess
import sys
from pathlib import Path
from threading import Lock

from .sessions import _digest


class ExternalWorkerLauncher:
    def __init__(self, project, port):
        self.project = Path(project).resolve()
        self.port = port
        self.directory = self.project / "data" / "tree-node-dsh"
        self._processes = {}
        self._lock = Lock()

    def state_files(self):
        root = self.directory.resolve()
        if not root.is_relative_to(self.project):
            return {}
        found = {}
        for candidate in sorted(root.rglob("*.json")):
            try:
                path = candidate.resolve()
                if not path.is_relative_to(root) or path.stat().st_size > 256 * 1024:
                    continue
                state = json.loads(path.read_text(encoding="utf-8"))
                tree = state.get("tree") if isinstance(state, dict) else None
                if not isinstance(tree, dict):
                    continue
                session, token = tree.get("session_id"), tree.get("token")
                if not isinstance(session, str) or not isinstance(token, str) or not token:
                    continue
                dsh = state.get("dsh")
                if isinstance(dsh, dict) and dsh.get("desktop_native") is True:
                    continue
                cwd = dsh.get("cwd") if isinstance(dsh, dict) else None
                if cwd is not None and not isinstance(cwd, str):
                    continue
                key = (session, _digest(token))
                found[key] = (path, cwd) if key not in found else None
            except (OSError, ValueError):
                continue
        return found

    def status(self, session, recipe):
        if recipe is None:
            return None
        with self._lock:
            process = self._processes.get(session)
            if process is None:
                return "ready"
            return "starting" if process.poll() is None else "failed"

    def start(self, session, recipe, workspace):
        with self._lock:
            process = self._processes.get(session)
            if process is not None and process.poll() is None:
                return "starting"
            path, previous_cwd = recipe
            cwd = Path(previous_cwd or workspace or self.project)
            if not cwd.is_absolute() or str(cwd).startswith(("\\\\", "//")) or not cwd.is_dir():
                raise ValueError("原工作目录不可用，请用原工作目录手动启动 DeepSeek 适配器")
            cmd = [sys.executable, "-m", "tree_node_dsh", "--base-url", f"http://127.0.0.1:{self.port}",
                   "--state-file", str(path), "--dsh-cwd", str(cwd), "--permission", "reject"]
            logs = (self.directory / "launch-logs").resolve()
            log_path = (logs / f"{session}.log").resolve()
            if not logs.is_relative_to(self.directory.resolve()) or log_path.parent != logs:
                raise ValueError("外部节点启动日志目录无效")
            try:
                logs.mkdir(parents=True, exist_ok=True)
                with log_path.open("ab") as log:
                    self._processes[session] = subprocess.Popen(
                        cmd, cwd=self.project, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    )
            except OSError as exc:
                raise ValueError("无法启动本机 DeepSeek 适配器") from exc
        return "starting"
