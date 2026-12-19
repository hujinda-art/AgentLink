"""Local panel endpoint. Browser requests can select clients but cannot supply file paths."""
import hashlib
import hmac
import json
import secrets
import time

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
