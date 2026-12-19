import hashlib
import json
import re
import sqlite3
from contextlib import closing

from agentlink.host.config import HOME, database
from agentlink.service import discover_port, exclusive, profile_key
from .client import SessionClient


def _legacy_identity(root, name):
    """Only reuse a port-scoped v0.1 identity if the current store recognizes it."""
    identities = {}
    with closing(sqlite3.connect(database().as_uri() + "?mode=ro", uri=True)) as db:
        for candidate in root.glob(f"[0-9]*/{name}.json"):
            old = json.loads(candidate.read_text(encoding="utf-8"))
            digest = hashlib.sha256(old["token"].encode()).hexdigest()
            if db.execute("SELECT 1 FROM agent_sessions WHERE id=? AND token_hash=?",
                          (old["session_id"], digest)).fetchone():
                identities[old["session_id"]] = old
    if len(identities) > 1:
        raise ValueError("多个旧身份同名，请检查旧会话凭据目录")
    return next(iter(identities.values()), None)


def load_credentials(name, port, *, create=False):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", name):
        raise ValueError("会话名称须由 1–40 个英文字母、数字、下划线或连字符组成")
    root = HOME / "data" / "agent-sessions"
    try:
        managed = port in (None, discover_port())
    except OSError:
        if port is None:
            raise
        managed = False
    key = profile_key()
    path = root / (f"db-{key}" if managed else str(port)) / f"{name}.json"
    with exclusive(path.with_suffix(".lock")):
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        credentials = _legacy_identity(root, name) if managed else None
        if credentials is None:
            if not create:
                raise ValueError(f"请先打开会话 {name}")
            credentials = SessionClient(port).request("", {"label": name})
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(credentials), encoding="utf-8")
        temp.replace(path)
        return credentials
