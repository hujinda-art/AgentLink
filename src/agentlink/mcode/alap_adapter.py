"""Session worker used by the managed MiniMax adapter."""
import logging
from .alap_core import (
    AdapterError,
    AlapClient,
    HostError,
    Store,
    decorate_skill,
    manifest_for,
    resolve_origin,
)


def log(message):
    logging.debug("MiniMax %s", message)


def native_session_from(config, store, native_session_id=None, title=None):
    identifier = native_session_id or config.get("native_session_id") or store.credential("native_session_id")
    if not identifier:
        raise AdapterError(
            "请在协作面板的「添加历史会话」中选择 MiniMax Code 会话。"
        )
    resolved_title = title or config.get("title") or store.credential("title")
    if not resolved_title:
        resolved_title = "MiniMax Code 会话 %s" % identifier
    session = {
        "native_session_id": identifier,
        "title": resolved_title,
        "discoverable": bool(config.get("discoverable", True)),
    }
    model = config.get("model")
    if model:
        session["model"] = model
    workspace = config.get("workspace")
    if workspace:
        session["workspace"] = workspace
    return session


class Adapter:
    def __init__(self, config, store=None):
        self.config = config
        self.store = store or Store()
        self.origin = resolve_origin(config)
        self.token = self.store.credential("token")
        self.client = AlapClient(self.origin, token=self.token)
        self.connection_id = self.store.credential("connection_id")
        self.generation = int(self.store.credential("generation") or 0)
        self.sequence = int(self.store.state("sequence") or 0)
        self.lease_seconds = int(self.store.state("lease_seconds") or 30)
        self.state = self.store.state("state") or "offline"

    # handshake --------------------------------------------------------
    def connect(self):
        manifest = manifest_for(self.config)
        native = native_session_from(self.config, self.store)
        try:
            response = self.client.connect(manifest, self.config["instance_id"], native, self.generation, self.config.get("_discovery_key"))
        except HostError as error:
            if error.code == "already_connected":
                # Another connection for this identity is still alive. Adopt it
                # instead of stealing it.
                log("宿主报告已连接，改为沿用现有连接")
                response = self.client.status()
            elif error.code == "stale_generation":
                current = self.client.status()
                self.generation = int(current.get("generation") or self.generation)
                response = self.client.connect(manifest, self.config["instance_id"], native, self.generation, self.config.get("_discovery_key"))
            else:
                raise
        self.connection_id = response.get("connection_id")
        self.generation = int(response.get("generation") or self.generation)
        self.lease_seconds = int(response.get("lease_seconds") or self.lease_seconds)
        self.state = response.get("state") or "unknown"
        self.sequence = int(response.get("sequence") or 0)
        self.store.set_credential("connection_id", self.connection_id)
        self.store.set_credential("generation", self.generation)
        self.store.set_credential("native_session_id", native["native_session_id"])
        self.store.set_credential("title", native["title"])
        self.store.set_state("lease_seconds", self.lease_seconds)
        self.store.set_state("state", self.state)
        self.store.set_state("sequence", self.sequence)
        log("已连接 connection_id=%s generation=%s lease=%ss" % (self.connection_id, self.generation, self.lease_seconds))
        return response

    def send_event(self, event_type):
        self.sequence += 1
        try:
            response = self.client.event(self.connection_id, self.sequence, event_type)
        except HostError as error:
            if error.code == "sequence_conflict":
                current = self.client.status()
                self.sequence = int(current["sequence"]) + 1
                response = self.client.event(self.connection_id, self.sequence, event_type)
            else:
                raise
        self.store.set_state("sequence", self.sequence)
        if response.get("state"):
            self.state = response["state"]
            self.store.set_state("state", self.state)
        if response.get("lease_seconds"):
            self.lease_seconds = int(response["lease_seconds"])
            self.store.set_state("lease_seconds", self.lease_seconds)
        return response

    def resync(self):
        current = self.client.status()
        self.connection_id = current.get("connection_id") or self.connection_id
        self.generation = int(current.get("generation") or self.generation)
        self.sequence = int(current.get("sequence") or self.sequence)
        self.state = current.get("state") or self.state
        self.lease_seconds = int(current.get("lease_seconds") or self.lease_seconds)
        self.store.set_credential("connection_id", self.connection_id)
        self.store.set_credential("generation", self.generation)
        self.store.set_state("sequence", self.sequence)
        self.store.set_state("state", self.state)
        self.store.set_state("lease_seconds", self.lease_seconds)
        return current

    # receiving --------------------------------------------------------
    def poll_pending(self, claim=True):
        response = self.client.pending()
        event = response.get("event")
        if not event:
            return None
        event_id = event.get("event_id")
        if event.get("type") != "task.available":
            return None
        expected = event.get("expected") or {}
        if claim:
            if self.state == "busy":
                log("原生窗口正在处理，委派保留在宿主队列中")
                return None
            claimed = self.client.claim(self.connection_id, expected, include_skill=True)
            task = claimed.get("task")
            if not task:
                log("领取结果为空，停止本次执行")
                return None
            topology = (task.get("skill") or {}).get("topology") or "tree"
            task = decorate_skill(task, topology)
            task["native_session_id"] = self.store.credential("native_session_id")
            self.store.put_task(
                task.get("task_id") or expected.get("task_id"),
                expected.get("attempt", 1),
                expected.get("stage", 1),
                event_id,
                task,
            )
            log("已领取任务 task_id=%s attempt=%s stage=%s" % (
                task.get("task_id"), expected.get("attempt"), expected.get("stage")))
            self.send_event("session.busy")
            return task
        return event

    def has_pending_local_task(self):
        return self.store.pending_task(self.store.credential("native_session_id")) is not None
