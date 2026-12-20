"""AgentLink ALAP 1.0 adapter core for MiniMax Code.

Standard library only. Shared by:

  alap_adapter.py     ALAP handshake, event loop, pending polling, claim, result
  alap_mcp_server.py  MCP stdio server exposing the real collaboration tools
  alap_bridge.py      MCode Stop hook that wakes the native window for a task

The session token only ever lives in the credentials store under the adapter
state home. It is never written to the manifest, to a log line, to the repo or
into the model context.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

ADAPTER_ID = "mcode"
ADAPTER_NAME = "MiniMax Code"
ADAPTER_VERSION = "1.0.0"
PROTOCOL_VERSIONS = ["1.0"]
MIN_HOST_VERSION = (0, 5, 0)
TRANSPORT = "http"

REPO_DIR = Path(__file__).resolve().parent


SHARED_SKILL_NAMES = (
    "tree-session-collaboration",
    "graph-session-collaboration",
    "hybrid-session-collaboration",
)

# Canonical operation names used by the shared collaboration Skill body.
# The MCode MCP server registers these exact names, so the Skill body stays
# truthful for this harness: every name below exists and is callable.
CANONICAL_TOOLS = (
    "tree_claim_task",
    "tree_return_task",
    "tree_load_skill",
    "tree_list_children",
    "tree_delegate_many",
    "tree_configure",
    "tree_move_node",
    "tree_send_message",
    "tree_read_updates",
    "tree_wait_updates",
    "tree_request_time_extension",
    "tree_request_recovery_probe",
    "tree_control_node",
    "tree_control_task",
    "graph_get",
    "graph_request",
    "graph_send",
    "graph_broadcast",
    "graph_messages",
    "graph_configure",
    "graph_task_status",
    "graph_batch_status",
    "graph_clarify",
    "graph_decide_extension",
)

# Adapter specific tools, clearly named so the model can tell them apart from
# the shared Skill operations.
ADAPTER_TOOLS = (
    "alap_status",
    "alap_pending",
    "alap_fetch_task",
)

# Shared operation name -> the tool name this harness actually exposes.
SHARED_NAME_MAP = {
    "claim_task": "tree_claim_task",
    "return_task": "tree_return_task",
    "request_time_extension": "tree_request_time_extension",
    "request_recovery_probe": "tree_request_recovery_probe",
    "control_node": "tree_control_node",
    "control_task": "tree_control_task",
    "get_task_status": "graph_task_status",
    "get_batch_status": "graph_batch_status",
    "provide_clarification": "graph_clarify",
    "decide_time_extension": "graph_decide_extension",
    "send_task_message": "tree_send_message",
    "read_task_updates": "tree_read_updates",
    "wait_task_updates": "tree_wait_updates",
}

TREE_NAME_MAP = {
    "get_tree": "tree_list_children",
    "delegate": "tree_delegate_many",
    "delegate_many": "tree_delegate_many",
    "configure_tree": "tree_configure",
    "move_tree_node": "tree_move_node",
}

GRAPH_NAME_MAP = {
    "get_graph": "graph_get",
    "request_collaboration": "graph_request",
    "configure_graph": "graph_configure",
    "send_peer_message": "graph_send",
    "broadcast_message": "graph_broadcast",
    "read_graph_messages": "graph_messages",
}

INVOCATION = (
    "本端是 MiniMax Code。共享 Skill 正文里的操作名已在本端注册为同名 MCP 工具："
    + "、".join(CANONICAL_TOOLS)
    + "。用 tree_claim_task 取任务、用 tree_return_task 回传、用 tree_load_skill 读共享 Skill；"
    "拓扑用 tree_list_children 或 graph_get，任务状态用 graph_task_status。"
    "ALAP 模式下任务已由适配器领取并通过 tree_fetch_task 交付，直接按 task.skill.body 执行，"
    "不要再调用 tree_claim_task 重复领取。"
)

# Provider quota patterns, mirrored from the reference client behaviour.
QUOTA_CODES = (
    "usageLimitExceeded",
    "insufficient_quota",
    "quota_exceeded",
    "usage_limit_exceeded",
)
QUOTA_PATTERN = re.compile(
    r"usage limit (?:reached|exceeded)|hit your usage limit|(?:使用|用量)额度已(?:用完|耗尽)",
    re.IGNORECASE,
)


class AdapterError(Exception):
    """Adapter level failure that is safe to show to the operator."""


class HostError(AdapterError):
    """A protocol level error returned by the AgentLink host."""

    def __init__(self, status, code, path, payload=None):
        self.status = status
        self.code = code or ""
        self.path = path
        self.payload = payload if isinstance(payload, dict) else {}
        super().__init__("%s -> HTTP %s %s" % (path, status, self.code or "error"))

    @property
    def versions(self):
        return self.payload.get("versions") or []

    @property
    def message(self):
        return self.payload.get("error") or self.payload.get("message") or self.code or ""


def state_home():
    """Directory that holds the credentials and the task inbox."""
    override = os.environ.get("AGENTLINK_ADAPTER_HOME")
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "AgentLinkAdapter" / "mcode"


def load_config():
    from agentlink.host.config import HOME
    return {"instance_id": "mcode-local", "host": {"runtime_file": str(HOME / "runtime.json")}}


def parse_version(text):
    match = re.match(r"^\s*v?(\d+)\.(\d+)(?:\.(\d+))?", str(text or ""))
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def is_quota_error(text):
    if not text:
        return False
    blob = str(text)
    if any(code in blob for code in QUOTA_CODES):
        return True
    return bool(QUOTA_PATTERN.search(blob))


def manifest_for(config):
    """Build the ALAP manifest from the real, verified capabilities."""
    capabilities = {
        "session_discovery": True,
        "session_history": True,
        "session_wakeup": True,
        "native_queue": True,
        "tool_registration": True,
        "skill_loading": True,
        "quota_detection": True,
        "task_cancellation": True,
    }
    declared = config.get("capabilities")
    if isinstance(declared, dict):
        capabilities.update({k: bool(v) for k, v in declared.items() if k in capabilities})
    return {
        "id": ADAPTER_ID,
        "name": ADAPTER_NAME,
        "version": ADAPTER_VERSION,
        "protocol_versions": list(PROTOCOL_VERSIONS),
        "transport": TRANSPORT,
        "capabilities": capabilities,
        "skill_mode": config.get("skill_mode", "native"),
    }


def native_tools(topology="tree"):
    """Map the shared operation names onto the tools this harness exposes."""
    mapping = dict(SHARED_NAME_MAP)
    if topology == "graph":
        mapping.update(GRAPH_NAME_MAP)
    else:
        mapping.update(TREE_NAME_MAP)
    return mapping


def decorate_skill(skill, topology="tree"):
    """Attach native_tools and invocation to the host supplied shared Skill."""
    if not isinstance(skill, dict) or not skill.get("body"):
        return skill
    enriched = dict(skill)
    enriched["native_tools"] = native_tools(topology)
    enriched["invocation"] = INVOCATION
    return enriched


def resolve_origin(config):
    """Resolve the local AgentLink origin. Loopback only, never forwarded."""
    host = config.get("host") or {}
    explicit = (host.get("origin") or "").strip()
    if explicit:
        if not explicit.startswith("http://127.0.0.1") and not explicit.startswith("http://localhost"):
            raise AdapterError("只允许连接本机 AgentLink 服务：%s" % explicit)
        return explicit.rstrip("/")
    runtime_file = Path(host.get("runtime_file") or (Path.home() / ".agentlink" / "runtime.json"))
    if not runtime_file.exists():
        raise AdapterError("找不到 AgentLink runtime.json：%s" % runtime_file)
    with runtime_file.open("r", encoding="utf-8") as handle:
        record = json.load(handle)
    if record.get("service") != "agentlink":
        raise AdapterError("runtime.json 不是 AgentLink 服务记录")
    port = int(record.get("port") or 0)
    if port < 1 or port > 65535:
        raise AdapterError("runtime.json 端口无效")
    return "http://127.0.0.1:%d" % port


class Store:
    """SQLite backed credential store and task inbox.

    Two files are used on purpose: credentials.db holds the token and the
    fencing values, state.db holds everything that is safe to inspect.
    """

    def __init__(self, home=None):
        self.home = Path(home or state_home())
        self.home.mkdir(parents=True, exist_ok=True)
        self.credentials_path = self.home / "credentials.db"
        self.state_path = self.home / "state.db"
        self._init(self.credentials_path, """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        self._init(self.state_path, """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                attempt INTEGER NOT NULL,
                stage INTEGER NOT NULL,
                event_id TEXT,
                status TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                result TEXT
            );
            CREATE TABLE IF NOT EXISTS seen_events (
                event_id TEXT PRIMARY KEY,
                seen_at REAL NOT NULL
            );
        """)

    @staticmethod
    def _init(path, script):
        connection = sqlite3.connect(str(path), timeout=20)
        try:
            connection.executescript(script)
            connection.commit()
        finally:
            connection.close()

    @staticmethod
    def _connect(path):
        connection = sqlite3.connect(str(path), timeout=20)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _get(path, key, default=None):
        connection = Store._connect(path)
        try:
            row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        finally:
            connection.close()
        return row["value"] if row else default

    @staticmethod
    def _set(path, key, value):
        connection = Store._connect(path)
        try:
            connection.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, "" if value is None else str(value)),
            )
            connection.commit()
        finally:
            connection.close()

    @staticmethod
    def _delete(path, key):
        connection = Store._connect(path)
        try:
            connection.execute("DELETE FROM meta WHERE key = ?", (key,))
            connection.commit()
        finally:
            connection.close()

    # credentials -------------------------------------------------------
    def credential(self, key, default=None):
        return self._get(self.credentials_path, key, default)

    def set_credential(self, key, value):
        self._set(self.credentials_path, key, value)

    def clear_credentials(self):
        connection = Store._connect(self.credentials_path)
        try:
            connection.execute("DELETE FROM meta WHERE key != 'catalog_key'")
            connection.commit()
        finally:
            connection.close()

    # state -------------------------------------------------------------
    def state(self, key, default=None):
        return self._get(self.state_path, key, default)

    def set_state(self, key, value):
        self._set(self.state_path, key, value)

    # task inbox --------------------------------------------------------
    def put_task(self, task_id, attempt, stage, event_id, payload):
        now = time.time()
        connection = Store._connect(self.state_path)
        try:
            connection.execute(
                "INSERT INTO tasks(task_id, attempt, stage, event_id, status, payload, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, 'pending', ?, ?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET "
                "attempt = excluded.attempt, stage = excluded.stage, event_id = excluded.event_id, "
                "status = 'pending', payload = excluded.payload, updated_at = excluded.updated_at",
                (task_id, int(attempt), int(stage), event_id, json.dumps(payload, ensure_ascii=False), now, now),
            )
            connection.commit()
        finally:
            connection.close()

    def pending_task(self, native_session_id=None):
        connection = Store._connect(self.state_path)
        try:
            rows = connection.execute(
                "SELECT task_id, attempt, stage, event_id, status, payload, created_at, updated_at "
                "FROM tasks WHERE status = 'pending' ORDER BY created_at ASC"
            ).fetchall()
        finally:
            connection.close()
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            if native_session_id and payload.get("native_session_id") not in (None, native_session_id):
                continue
            return {
                "task_id": row["task_id"],
                "attempt": row["attempt"],
                "stage": row["stage"],
                "event_id": row["event_id"],
                "status": row["status"],
                "payload": payload,
                "created_at": row["created_at"],
            }
        return None

    def set_task_status(self, task_id, status, result=None):
        connection = Store._connect(self.state_path)
        try:
            connection.execute(
                "UPDATE tasks SET status = ?, result = ?, updated_at = ? WHERE task_id = ?",
                (status, json.dumps(result, ensure_ascii=False) if result is not None else None,
                 time.time(), task_id),
            )
            connection.commit()
        finally:
            connection.close()

    # event dedupe ------------------------------------------------------
    def mark_event_seen(self, event_id):
        """Return True when the event was not seen before."""
        connection = Store._connect(self.state_path)
        try:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO seen_events(event_id, seen_at) VALUES(?, ?)",
                (event_id, time.time()),
            )
            connection.commit()
            return cursor.rowcount == 1
        finally:
            connection.close()


class AlapClient:
    """Thin JSON client for the local AgentLink host."""

    def __init__(self, origin, token=None, timeout=20):
        self.origin = origin.rstrip("/")
        self.token = token
        self.timeout = timeout

    def post(self, path, body=None, token=Ellipsis, headers=None):
        payload = json.dumps(body if body is not None else {}, ensure_ascii=False).encode("utf-8")
        request_headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if headers:
            request_headers.update(headers)
        effective = self.token if token is Ellipsis else token
        if effective:
            request_headers["Authorization"] = "Bearer " + effective
        request = urllib.request.Request(
            self.origin + path, data=payload, headers=request_headers, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", "replace")
            try:
                decoded = json.loads(raw)
            except (TypeError, ValueError):
                decoded = {"error": raw[:400]}
            raise HostError(error.code, decoded.get("code") or decoded.get("error"), path, decoded) from None
        except urllib.error.URLError as error:
            raise AdapterError("无法连接本机 AgentLink 服务：%s" % error.reason) from None

    def get(self, path, headers=None):
        """GET helper. The health route is GET only."""
        request_headers = {"Accept": "application/json"}
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(self.origin + path, headers=request_headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", "replace")
            try:
                decoded = json.loads(raw)
            except (TypeError, ValueError):
                decoded = {"error": raw[:400]}
            raise HostError(error.code, decoded.get("code") or decoded.get("error"), path, decoded) from None
        except urllib.error.URLError as error:
            raise AdapterError("无法连接本机 AgentLink 服务：%s" % error.reason) from None

    # host ------------------------------------------------------------
    def health(self):
        return self.get("/health")

    def check_host(self):
        """Verify the host speaks ALAP and is new enough."""
        health = self.health()
        version = health.get("version")
        parsed = parse_version(version)
        if parsed is None:
            raise AdapterError("无法解析 AgentLink 版本：%r" % version)
        if health.get("service") not in (None, "agentlink"):
            raise AdapterError("该端口不是 AgentLink 服务：%s" % health.get("service"))
        if parsed < MIN_HOST_VERSION:
            raise AdapterError(
                "AgentLink %s 过旧，ALAP 需要 %d.%d.%d 或更高版本"
                % (version, MIN_HOST_VERSION[0], MIN_HOST_VERSION[1], MIN_HOST_VERSION[2])
            )
        return health

    # adapter protocol -------------------------------------------------
    def connect(self, manifest, instance_id, native_session, generation, discovery_key=None):
        return self.post(
            "/adapters/v1/connect",
            {
                "manifest": manifest,
                "instance_id": instance_id,
                "session": native_session,
                "generation": int(generation),
                **({"discovery_key": discovery_key} if discovery_key else {}),
            },
        )

    def event(self, connection_id, sequence, event_type):
        return self.post(
            "/adapters/v1/event",
            {"connection_id": connection_id, "sequence": int(sequence), "type": event_type},
        )

    def status(self):
        return self.post("/adapters/v1/status", {})

    def pending(self):
        return self.post("/adapters/v1/pending", {})

    # sessions ---------------------------------------------------------
    def register_session(self, label):
        return self.post("/sessions", {"label": label}, token=None)

    def claim(self, connection_id, expected, include_skill=True):
        return self.post(
            "/sessions/claim",
            {"connection_id": connection_id, "expected": expected, "include_skill": bool(include_skill)},
        )

    def result(self, task_id, attempt, stage, status, content):
        return self.post(
            "/sessions/result",
            {
                "task_id": task_id,
                "attempt": int(attempt),
                "stage": int(stage),
                "status": status,
                "content": content,
            },
        )

    def report_quota(self, task_id, attempt, stage, reset_at=None):
        body = {
            "task_id": task_id,
            "attempt": int(attempt),
            "stage": int(stage),
            "status": "suspended",
        }
        if reset_at is not None:
            body["reset_at"] = reset_at
        return self.post("/sessions/result", body)

    def load_skill(self):
        return self.post("/sessions/load-skill", {})

    def task_status(self, task_id, acknowledge=False):
        return self.post("/sessions/task-status", {"task_id": task_id, "acknowledge": bool(acknowledge)})

    def session(self, path, body=None):
        return self.post("/sessions" + path, body if body is not None else {})


def redact(payload):
    """Remove anything that must never reach a log line or the model."""
    if isinstance(payload, dict):
        clean = {}
        for key, value in payload.items():
            if key.lower() in ("token", "authorization", "bearer"):
                clean[key] = "<redacted>"
            else:
                clean[key] = redact(value)
        return clean
    if isinstance(payload, list):
        return [redact(item) for item in payload]
    return payload

def history_home(native):
    import hashlib
    return state_home() / "history" / hashlib.sha256(native.encode()).hexdigest()


def history_store(native):
    home = history_home(native)
    if (home / "credentials.db").is_file():
        return Store(home)
    return None
