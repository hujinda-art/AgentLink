"""Local panel endpoint. Browser requests can select clients but cannot supply file paths."""
import hashlib
import hmac
import json
import secrets
import time

from . import adapter_protocol as alap
from agentlink import integrations as installer
from agentlink.host.config import HOME
from agentlink.service import exclusive

_KEY = secrets.token_bytes(32)


def signature(options, changes, expires):
    mac = hmac.new(_KEY, digestmod="sha256")
    mac.update(json.dumps([options, expires], sort_keys=True).encode())
    for path, before, after in changes:
        for content in (str(path).encode(), before, after):
            mac.update(b"-" if content is None else b"+" + hashlib.sha256(content).digest())
    return mac.hexdigest()


def overview(sessions):
    rows = installer.inventory()
    backends = {"codex": "codex", "deepseek-harness": "dsh", "opencode": "opencode"}
    counts = dict.fromkeys(backends.values(), 0)
    with sessions._transaction() as (db, _):
        for sid, backend in db.execute(
                "SELECT session_id,backend FROM agent_session_runtime WHERE discoverable=1"):
            if backend in backends and sessions._worker_status(db, sid)["status"] == "online":
                counts[backends[backend]] += 1
    for row in rows:
        name = row["id"]
        signal = HOME / "data" / ("tree-node-" + name) / ".adapter-active"
        try:
            recent = 0 <= time.time() - signal.stat().st_mtime < 20
        except OSError:
            recent = False
        row.update(adapter_recent=recent, online=counts[name])
    return {"clients": rows, "first_run": not (HOME / "setup.done").is_file()}


def process(data):
    if data == {"action": "finish_setup"}:
        (HOME / "setup.done").touch()
        return {"finished": True}
    if set(data) not in ({"clients", "action", "replace"}, {"clients", "action", "replace", "confirmation"}):
        raise ValueError("无效的安装请求")
    options = {k: data[k] for k in ("clients", "action", "replace")}

    def prepare():
        return installer.prepare(options["clients"], options["action"], options["replace"])

    try:
        if "confirmation" not in data:
            changes = prepare()
            expires = int(time.time()) + 300
            return {"changes": installer.summary(changes), "confirmation": {
                "expires": expires, "signature": signature(options, changes, expires)}}
        token = data["confirmation"]
        if not isinstance(token, dict) or type(token.get("expires")) is not int or token["expires"] < time.time():
            raise ValueError("预览已失效，请重新预览")
        with exclusive(HOME / "integrations.lock"):
            changes = prepare()
            proof = signature(options, changes, token["expires"])
            if not changes or not hmac.compare_digest(proof.encode(), str(token.get("signature")).encode()):
                raise ValueError("预览已失效或配置已变化，请重新预览")
            installer.apply(changes)
        return {"applied": True}
    except (OSError, RuntimeError, KeyError, TypeError) as exc:
        raise ValueError("无法操作配置，请检查文件权限、安装记录及是否有其他安装进程") from exc


def manage_adapter(sessions, data):
    if set(data) == {"action","id","instance_id","native_session_id","selected"} and data["action"] == "select":
        return alap.choose(sessions, data)
    # Only allowlisted packages can install integrations.
    if set(data) == {"action", "manifest"} and data["action"] == "import":
        try:
            manifest = alap.validate(alap.Manifest, data["manifest"])
            alap.negotiate(manifest)
        except alap.ProtocolError as exc:
            raise ValueError("请检查 ALAP 声明文件、协议版本和能力组合 (" + exc.code + ")") from None
        if manifest.id == "mcode":
            from agentlink.mcode.managed import install
            install(manifest)
        with sessions._transaction() as (db, _):
            db.execute("""INSERT INTO adapter_manifests VALUES (?,?)
                          ON CONFLICT(id) DO UPDATE SET manifest=excluded.manifest""",
                       (manifest.id, manifest.model_dump_json()))
            if manifest.id == "mcode":
                db.execute("INSERT OR IGNORE INTO managed_adapters VALUES (?)", (manifest.id,))
        if manifest.id == "mcode":
            sessions.mcode_manager.start()
            return {"id": manifest.id, "managed": True}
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
        if data["id"] == "mcode":
            sessions.mcode_manager.close()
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
                title=row["native_title"], state=alap.state(sessions, row),
                presence=sessions._worker_status(db, row["session_id"])["status"],
                matches=identity not in manifests or manifests[identity] == manifest))
        instances = alap.inventory(sessions, db, manifests)
    return {"manifests": list(manifests.values()), "connections": connections, "instances": instances}
