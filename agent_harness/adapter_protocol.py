"""ALAP v1. Session tokens authenticate one endpoint, never an entire adapter."""
import json
import hashlib
from .session_protocol import ACTIVE_STATUSES
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

VERSIONS = ("1.0",)
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}$")]
Capability = Literal["session_discovery", "session_history", "session_wakeup", "native_queue",
                     "tool_registration", "skill_loading", "quota_detection", "task_cancellation"]
Version = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,3}[.][0-9]{1,3}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160, pattern=r"^[^\x00-\x1f]+$")]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Manifest(Record):
    id: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
    name: Text
    version: Identifier
    protocol_versions: list[Version] = Field(min_length=1, max_length=16)
    transport: Literal["http"]
    capabilities: dict[Capability, bool]
    skill_mode: Literal["native", "dynamic", "injected", "none"]


class NativeSession(Record):
    native_session_id: Text
    title: Text
    model: Text | None = None
    workspace: str = Field(default="", max_length=1024, pattern=r"^[^\x00-\x1f]*$")
    discoverable: bool = False


class HistoryItem(Record):
    native_session_id: Text
    title: Text
    workspace: str = Field(default="", max_length=1024, pattern=r"^[^\x00-\x1f]*$")
    updated_at_ms: int = Field(default=0, ge=0, le=2**53-1)


class Catalog(Record):
    adapter_id: Identifier
    instance_id: Identifier
    sessions: list[HistoryItem] = Field(max_length=100)
    offset: int = Field(default=0, ge=0)
    more: bool = False


class Connect(Record):
    discovery_key: Identifier | None = None
    manifest: Manifest
    instance_id: Identifier
    session: NativeSession
    generation: int = Field(ge=0, le=2**53-1)


class Event(Record):
    connection_id: Identifier
    sequence: int = Field(ge=1, le=2**53-1)
    type: Literal["heartbeat", "session.ready", "session.busy", "session.error", "session.offline"]


class Pending(Record):
    notifications: bool = False


class Status(Record):
    pass


REQUESTS = {"connect": Connect, "event": Event, "status": Status, "pending": Pending, "capabilities": Status}


class ProtocolError(Exception):
    def __init__(self, code, status=409):
        self.code, self.status = code, status


def validate(model, body):
    try:
        return model.model_validate(body)
    except ValidationError:
        raise ProtocolError("invalid_request", 400) from None


def negotiate(manifest):
    version = next((v for v in VERSIONS if v in manifest.protocol_versions), None)
    if not version:
        raise ProtocolError("unsupported_version", 422)
    caps = manifest.capabilities
    if (bool(caps.get("skill_loading")) != (manifest.skill_mode != "none")
            or (caps.get("native_queue") and not caps.get("session_wakeup"))):
        raise ProtocolError("invalid_capabilities", 422)
    return version


def state(host, row):
    if not row or host._leases.get(row["session_id"], {}).get(row["connection_id"], 0) <= host._clock():
        return "offline"
    return row["state"]


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def catalog(host, db, token, data):
    req = validate(Catalog, data)
    key = req.adapter_id, req.instance_id
    manifest = db.execute("SELECT manifest FROM adapter_manifests WHERE id=?", key[:1]).fetchone()
    if not manifest or not json.loads(manifest[0])["capabilities"].get("session_discovery"):
        raise ProtocolError("discovery_not_enabled", 403)
    if not 32 <= len(token) <= 80 or not token.isalnum() or not token.isascii():
        raise ProtocolError("invalid_instance_key", 403)
    db.execute("INSERT OR IGNORE INTO adapter_instances VALUES (?,?,?)", (*key, digest(token)))
    if not db.execute("SELECT 1 FROM adapter_instances WHERE adapter_id=? AND instance_id=? AND digest=?",
                      (*key, digest(token))).fetchone():
        raise ProtocolError("instance_key_conflict", 403)
    # Publish a complete snapshot only. Never persist unselected history or message bodies.
    caches = host.__dict__.setdefault("_adapter_catalogs", {})
    cache = caches.setdefault(key, {})
    pending = cache.get("partial", {}) if req.offset else {}
    if len(pending) != req.offset or req.offset + len(req.sessions) > 100000:
        raise ProtocolError("invalid_offset")
    batch = {x.native_session_id: x.model_dump() for x in req.sessions}
    if len(batch) != len(req.sessions) or pending.keys() & batch.keys():
        raise ProtocolError("duplicate_session")
    pending.update(batch)
    if req.more:
        cache["partial"] = pending
        return {"offset": len(pending)}
    cache.clear()
    cache.update(items=pending, until=host._clock() + 30)
    selected = [r[0] for r in db.execute(
        "SELECT native_id FROM adapter_choices WHERE adapter_id=? AND instance_id=?", key)]
    for native in selected:
        if native in pending:
            db.execute("""UPDATE agent_session_runtime SET native_title=? WHERE session_id=(
                SELECT session_id FROM adapter_connections WHERE adapter_id=? AND instance_id=? AND native_id=?)
                AND native_title IS NOT ?""", (pending[native]["title"], *key, native, pending[native]["title"]))
    return {"selected": [x for x in selected if x in pending], "lease_seconds": 30}


def inventory(host, db, manifests):
    result = []
    for row in db.execute("SELECT adapter_id,instance_id FROM adapter_instances"):
        key = tuple(row)
        if key[0] not in manifests:
            continue
        cache = getattr(host, "_adapter_catalogs", {}).get(key, {})
        online = cache.get("until", 0) > host._clock()
        items = dict(cache.get("items", {})) if online else {}
        selected = {r[0] for r in db.execute(
            "SELECT native_id FROM adapter_choices WHERE adapter_id=? AND instance_id=?", key)}
        for native in sorted(selected - items.keys()):
            items[native] = dict(title="暂不可用", native_session_id=native, unavailable=True)
        result.append(dict(id=key[0], instance_id=key[1], online=online,
                           sessions=[dict(x, selected=n in selected) for n,x in items.items()]))
    return result


def choose(host, data):
    key = data["id"], data["instance_id"], data["native_session_id"]
    if not all(isinstance(x, str) and x for x in key) or type(data["selected"]) is not bool:
        raise ValueError("会话选择无效")
    with host._transaction() as (db, staged):
        cache = getattr(host, "_adapter_catalogs", {}).get(key[:2], {})
        if data["selected"]:
            if (cache.get("until", 0) <= host._clock() or key[2] not in cache.get("items", {})
                    or not db.execute("SELECT 1 FROM adapter_manifests WHERE id=?", key[:1]).fetchone()):
                raise ValueError("适配器离线或会话不可用，请刷新")
            db.execute("INSERT OR IGNORE INTO adapter_choices VALUES (?,?,?)", key)
        elif db.execute("DELETE FROM adapter_choices WHERE adapter_id=? AND instance_id=? AND native_id=?", key).rowcount:
            row = db.execute("SELECT * FROM adapter_connections WHERE adapter_id=? AND instance_id=? AND native_id=?", key).fetchone()
            if row:
                sid = row["session_id"]
                if db.execute(f"""SELECT 1 FROM agent_session_tree_members WHERE session_id=?
                    UNION ALL SELECT 1 FROM agent_bindings WHERE active AND ? IN (parent_id,child_id)
                    UNION ALL SELECT 1 FROM agent_tasks WHERE status IN {ACTIVE_STATUSES}
                    AND ? IN (parent_id,child_id)""", (sid,sid,sid)).fetchone():
                    raise ValueError("请先结束任务并解除协作绑定")
                db.execute("UPDATE agent_session_runtime SET discoverable=0 WHERE session_id=?", (sid,))
                db.execute("UPDATE adapter_connections SET state='offline' WHERE session_id=?", (sid,))
                host._set_presence(db, staged, sid, row["connection_id"], False)
    return {"selected": data["selected"]}


def connect(db, sid, row, req):
    m, s = req.manifest, req.session
    version = negotiate(m)
    key = (m.id, req.instance_id, s.native_session_id)
    owner = db.execute("SELECT digest FROM adapter_instances WHERE adapter_id=? AND instance_id=?", key[:2]).fetchone()
    if owner or req.discovery_key:
        if not owner or digest(req.discovery_key or "") != owner[0] or not db.execute(
                "SELECT 1 FROM adapter_choices WHERE adapter_id=? AND instance_id=? AND native_id=?", key).fetchone():
            raise ProtocolError("session_not_selected", 403)
    if req.generation != (row["generation"] if row else 0):
        raise ProtocolError("stale_generation")
    if row and key != (row["adapter_id"], row["instance_id"], row["native_id"]):
        raise ProtocolError("identity_conflict")
    if not row and db.execute(
        """SELECT 1 FROM agent_session_runtime WHERE session_id=?
           UNION ALL SELECT 1 FROM codex_tree_sessions WHERE session_id=?
           UNION ALL SELECT 1 FROM agent_session_workers WHERE session_id=?
           UNION ALL SELECT 1 FROM adapter_connections WHERE adapter_id=? AND instance_id=? AND native_id=?""",
        (sid, sid, sid, *key),
    ).fetchone():
        raise ProtocolError("identity_conflict")
    connection = uuid4().hex
    db.execute("""INSERT INTO adapter_connections
        (session_id,adapter_id,instance_id,native_id,generation,connection_id,protocol,manifest,state,seq)
        VALUES(?,?,?,?,?,?,?,?,'unknown',0)
        ON CONFLICT(session_id) DO UPDATE SET generation=excluded.generation,
        connection_id=excluded.connection_id,protocol=excluded.protocol,manifest=excluded.manifest,
        state='unknown',seq=0,last_event=NULL""",
        (sid, *key, req.generation + 1, connection, version, m.model_dump_json()))
    # Namespace self-declared IDs so they cannot acquire built-in backend behavior.
    db.execute("""INSERT INTO agent_session_runtime
        (session_id,backend,model_name,discoverable,workspace,native_session_id,native_title)
        VALUES(?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET
        model_name=excluded.model_name, discoverable=excluded.discoverable,
        workspace=excluded.workspace, native_title=excluded.native_title""",
        (sid, "alap:" + m.id, s.model, s.discoverable, s.workspace or None, s.native_session_id, s.title))
    return connection


def dispatch(host, token, action, data):
    if action == "catalog":
        with host._transaction() as (db, _):
            return catalog(host, db, token, data)
    if action not in REQUESTS:
        raise ProtocolError("unknown_operation", 404)
    with host._transaction() as (db, staged):
        sid = host._session(db, token)
        req = validate(REQUESTS[action], data)
        row = db.execute("SELECT * FROM adapter_connections WHERE session_id=?", (sid,)).fetchone()
        if action == "connect":
            if state(host, row) != "offline":
                raise ProtocolError("already_connected")
            lease = connect(db, sid, row, req)
            host._set_presence(db, staged, sid, lease, True)
        elif not row:
            raise ProtocolError("not_connected")
        elif action == "capabilities":
            return {"protocol_version": row["protocol"], "session_id": sid,
                    "features": {"dispatch_task": True, "message_wake": True, "board_wake": True},
                    "strict_active": bool(host.board.for_member(db, sid))}
        elif action == "event":
            if row["connection_id"] != req.connection_id:
                raise ProtocolError("stale_connection")
            if req.sequence == row["seq"] and req.type == row["last_event"]:
                pass  # Replay of the latest ACK cannot extend the lease.
            elif req.sequence != row["seq"] + 1:
                raise ProtocolError("sequence_conflict")
            elif state(host, row) == "offline":
                raise ProtocolError("lease_expired")
            else:
                next_state = {"heartbeat": row["state"], "session.ready": "idle",
                              "session.busy": "busy", "session.error": "error",
                              "session.offline": "offline"}[req.type]
                db.execute("UPDATE adapter_connections SET state=?,seq=?,last_event=? WHERE session_id=?",
                           (next_state, req.sequence, req.type, sid))
                host._set_presence(db, staged, sid, req.connection_id, next_state != "offline")
        elif action == "pending":
            host._expire(db, staged)
            event = None
            if state(host, row) == "idle":
                offer = host._pending_delivery(db, sid, notifications=req.notifications)
                expected = offer["expected"]
                if expected:
                    key = "{task_id}:{attempt}:{stage}".format(**expected)
                    kind = ("notification.available" if expected["task_id"].startswith(("mail-", "board-"))
                            else "task.available")
                    event = dict(type=kind, event_id=key, **offer)
            return {"protocol_version": row["protocol"], "session_id": sid, "event": event}
        row = db.execute("SELECT * FROM adapter_connections WHERE session_id=?", (sid,)).fetchone()
        return dict(session_id=sid, protocol_version=row["protocol"], instance_id=row["instance_id"],
                    native_session_id=row["native_id"], connection_id=row["connection_id"],
                    generation=row["generation"], sequence=row["seq"], state=state(host, row),
                    lease_seconds=host._presence_ttl, manifest=json.loads(row["manifest"]),
                    presence=host._presence(db, sid))


def manage_adapter(sessions, data):
    if set(data) == {"action","id","instance_id","native_session_id","selected"} and data["action"] == "select":
        return choose(sessions, data)
    # Import declarations as data only.
    if set(data) == {"action", "manifest"} and data["action"] == "import":
        try:
            manifest = validate(Manifest, data["manifest"])
            negotiate(manifest)
        except ProtocolError as exc:
            raise ValueError("请检查 ALAP 声明文件、协议版本和能力组合 (" + exc.code + ")") from None
        with sessions._transaction() as (db, _):
            db.execute("""INSERT INTO adapter_manifests VALUES (?,?)
                          ON CONFLICT(id) DO UPDATE SET manifest=excluded.manifest""",
                       (manifest.id, manifest.model_dump_json()))
        return {"id": manifest.id}
    if set(data) == {"action", "id"} and data["action"] == "forget" and isinstance(data["id"], str):
        with sessions._transaction() as (db, _):
            if db.execute("SELECT 1 FROM adapter_choices WHERE adapter_id=?", (data["id"],)).fetchone():
                raise ValueError("请先移出已接入的历史会话")
            catalogs = getattr(sessions, "_adapter_catalogs", {})
            for key in list(catalogs):
                if key[0] == data["id"]:
                    del catalogs[key]
            db.execute("DELETE FROM managed_adapters WHERE id=?", (data["id"],))
            db.execute("DELETE FROM adapter_manifests WHERE id=?", (data["id"],))
        return {"removed": True}
    raise ValueError("无效的适配器管理请求")


def adapter_inventory(sessions):
    with sessions._transaction() as (db, _):
        manifests = {key: json.loads(doc) for key, doc in
                     db.execute("SELECT id,manifest FROM adapter_manifests ORDER BY id")}
        connections = []
        for row in db.execute("""SELECT a.*, r.native_title FROM adapter_connections a
                JOIN agent_session_runtime r ON r.session_id=a.session_id
                WHERE r.discoverable=1 ORDER BY a.adapter_id,r.native_title"""):
            manifest = json.loads(row["manifest"])
            identity = row["adapter_id"]
            connections.append(dict(id=identity, name=manifest["name"], version=manifest["version"],
                title=row["native_title"], state=state(sessions, row),
                presence=sessions._worker_status(db, row["session_id"])["status"],
                matches=identity not in manifests or manifests[identity] == manifest))
        instances = inventory(sessions, db, manifests)
    return {"manifests": list(manifests.values()), "connections": connections, "instances": instances}

def adapter_kit():
    """Export only the published examples and current tool and skill contracts."""
    from io import BytesIO
    from pathlib import Path
    from zipfile import ZipFile, ZIP_DEFLATED

    here = Path(__file__).resolve().parent
    root = "AgentLink-Adapter-Kit/"
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for name in ("LICENSE", "START-HERE.md", "README.md", "adapter.example.json", "connect.example.json",
                     "Manifest.schema.json", "Connect.schema.json", "NativeSession.schema.json", "Event.schema.json"):
            subdir = "" if name in ("LICENSE", "START-HERE.md") else "alap-v1/"
            archive.write(here / "adapter_kit" / name, root + subdir + name)
        for name in ("server.py", "tree_task_tools.mjs", "adapter_protocol.py"):
            archive.write(here / name, root + "reference/" + name)
        archive.write(here.parent / "tests/test_adapter_protocol.py", root + "reference/test_adapter_protocol.py")
        for topology in ("tree", "graph", "hybrid"):
            skill = f"{topology}-session-collaboration/SKILL.md"
            archive.write(here.parent / ".agents/skills" / skill, root + "skills/" + skill)
    return output.getvalue()
