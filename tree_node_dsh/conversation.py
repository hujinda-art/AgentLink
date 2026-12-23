"""Read an exact saved DeepSeek conversation without opening a new turn."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path


def find_conversation_log(session_id, *, home=None):
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,159}", session_id):
        return None
    home = home or os.getenv("DSH_HOME") or Path.home() / ".dsh"
    root = (Path(home) / "sessions").resolve()
    try:
        paths = []
        for folder in root.glob("*"):
            log = (folder / session_id / "session.v4.jsonl.zstd").resolve()
            if log.is_relative_to(root) and log.is_file():
                paths.append(log)
        return paths[0] if len(paths) == 1 else None
    except (OSError, RuntimeError):
        return None


def conversation_metadata(session_id, *, home=None):
    node = shutil.which("node")
    helper = Path(__file__).with_name("dsh_conversation.cjs")
    log = find_conversation_log(session_id, home=home)
    if not node or log is None or not helper.is_file():
        return {}
    try:
        result = subprocess.run(
            [node, str(helper), str(log), session_id], check=True, capture_output=True,
            encoding="utf-8", timeout=5, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        name = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    if not isinstance(name, dict):
        return {}
    return {key: " ".join(name[key].split())[:160] for key in ("title", "preview")
            if isinstance(name.get(key), str) and name[key].strip()}
