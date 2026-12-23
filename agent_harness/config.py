import os
import re
from pathlib import Path

ENV_PATH = Path(__file__).resolve().parents[1] / ".env"


def tree_stage_timeout():
    return float(os.getenv("AGENT_TREE_STAGE_TIMEOUT_SECONDS", "90"))


def session_hard_grace():
    return float(os.getenv("AGENT_SESSION_HARD_GRACE_SECONDS", "120"))


def session_inbox_capacity():
    return int(os.getenv("AGENT_SESSION_INBOX_CAPACITY", "8"))


def session_task_timeout():
    return float(os.getenv("AGENT_SESSION_TASK_TIMEOUT_SECONDS", "600"))


def session_max_task_timeout():
    return float(os.getenv("AGENT_SESSION_MAX_TASK_TIMEOUT_SECONDS", "1800"))


def session_payload_retention():
    return {
        "consumed_payload_ttl": float(os.getenv("AGENT_SESSION_CONSUMED_PAYLOAD_TTL_SECONDS", "60")),
        "unread_payload_ttl": float(os.getenv("AGENT_SESSION_UNREAD_PAYLOAD_TTL_SECONDS", "900")),
        "batch_result_ttl": float(os.getenv("AGENT_SESSION_BATCH_RESULT_TTL_SECONDS", "900")),
    }


def load_env(path: Path = ENV_PATH):
    """Load literal KEY=VALUE settings, keeping existing environment values."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return

    settings = {}
    for number, line in enumerate(lines, 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, separator, raw_value = line.partition("=")
        key = key.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"{path.name}:{number}: expected KEY=VALUE")

        value = raw_value.strip()
        if value.startswith(("'", '"')):
            quoted = re.fullmatch(r"""(['"])(.*?)\1(?:\s+#.*)?""", value)
            if not quoted:
                raise ValueError(f"{path.name}:{number}: invalid quoted value")
            value = quoted[2]
        else:
            value = re.split(r"\s+#", raw_value, maxsplit=1)[0].strip()
        if "\x00" in value:
            raise ValueError(f"{path.name}:{number}: invalid value")
        settings[key] = value

    for key, value in settings.items():
        os.environ.setdefault(key, value)
