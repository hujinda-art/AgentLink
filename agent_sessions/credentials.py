import json
import re
from pathlib import Path

from .client import SessionClient


def load_credentials(name, port, *, create=False):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", name):
        raise ValueError("会话名称须由 1–40 个英文字母、数字、下划线或连字符组成")
    project = Path(__file__).resolve().parents[1]
    path = project / "data" / "agent-sessions" / str(port) / f"{name}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not create:
            raise ValueError(f"请先打开会话 {name}") from None
    credentials = SessionClient(port).request("", {"label": name})
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as file:
        json.dump(credentials, file)
    return credentials
