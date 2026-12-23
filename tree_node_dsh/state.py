"""Durable adapter state: Tree identity, DSH session id, and a parked result.

The file is written atomically so that a crash never leaves a half state behind.
It lives under ``data/`` by default, which this repository already git-ignores,
because it contains a Tree bearer token.
"""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path


class StateStore:
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        if not raw.strip():
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError(f"状态文件格式无效：{self.path}")
        return data

    def save(self, state):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=str(self.path.parent), prefix=".state-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def update(self, **parts):
        state = self.load()
        state.update(parts)
        self.save(state)
        return state

    @contextmanager
    def worker_lock(self):
        """Permit one adapter process to claim tasks for this state file."""
        path = self.path.resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(path.suffix + ".lock").open("a+b") as lock:
            try:
                if os.name == "nt":
                    import msvcrt

                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise OSError("已有 DeepSeek 适配器正在使用这个状态文件") from exc
            yield
