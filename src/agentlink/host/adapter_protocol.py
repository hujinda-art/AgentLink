"""ALAP v1. Session tokens authenticate one endpoint, never an entire adapter."""
import json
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


class Connect(Record):
    manifest: Manifest
    instance_id: Identifier
    session: NativeSession
    generation: int = Field(ge=0, le=2**53-1)


class Event(Record):
    connection_id: Identifier
    sequence: int = Field(ge=1, le=2**53-1)
    type: Literal["heartbeat", "session.ready", "session.busy", "session.error", "session.offline"]


class Status(Record):
    pass


REQUESTS = {"connect": Connect, "event": Event, "status": Status, "pending": Status}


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


TABLE = """
    CREATE TABLE IF NOT EXISTS adapter_manifests (
        id TEXT PRIMARY KEY, manifest TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS adapter_connections (
        session_id TEXT PRIMARY KEY REFERENCES agent_sessions(id),
        adapter_id TEXT NOT NULL, instance_id TEXT NOT NULL, native_id TEXT NOT NULL,
        generation INTEGER NOT NULL, connection_id TEXT NOT NULL, protocol TEXT NOT NULL,
        manifest TEXT NOT NULL, state TEXT NOT NULL, seq INTEGER NOT NULL, last_event TEXT,
        UNIQUE(adapter_id, instance_id, native_id)
    );
"""


def state(host, row):
    if not row or host._leases.get(row["session_id"], {}).get(row["connection_id"], 0) <= host._clock():
        return "offline"
    return row["state"]


def connect(db, sid, row, req):
    m, s = req.manifest, req.session
    version = negotiate(m)
    key = (m.id, req.instance_id, s.native_session_id)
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
            offer = host._pending_delivery(db, sid)
            expected = offer["expected"]
            event = None
            if expected:
                key = "{task_id}:{attempt}:{stage}".format(**expected)
                event = dict(type="task.available", event_id=key, **offer)
            return {"protocol_version": row["protocol"], "session_id": sid, "event": event}
        row = db.execute("SELECT * FROM adapter_connections WHERE session_id=?", (sid,)).fetchone()
        return dict(session_id=sid, protocol_version=row["protocol"], instance_id=row["instance_id"],
                    native_session_id=row["native_id"], connection_id=row["connection_id"],
                    generation=row["generation"], sequence=row["seq"], state=state(host, row),
                    lease_seconds=host._presence_ttl, manifest=json.loads(row["manifest"]),
                    presence=host._presence(db, sid))
