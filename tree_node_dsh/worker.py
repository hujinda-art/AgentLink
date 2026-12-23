"""Claim / execute / return loop for a Tree child node hosted by the DSH Harness."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from uuid import uuid4

from .acp import AcpError, AcpSessionBusy
from .tree_api import TreeAPIError
from .conversation import conversation_metadata

LOG = logging.getLogger("tree_node_dsh.worker")


class Presence:
    """Keeps the child node ``online`` with a short lease and revokes it on exit."""

    def __init__(self, client, *, interval=5.0):
        self.client = client
        self.interval = interval
        self.lease = uuid4().hex
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="tree-presence", daemon=True)
        self._warned = False

    def _send(self, active):
        try:
            reply = self.client.presence(self.lease, active)
            self._warned = False
            return reply
        except TreeAPIError as exc:
            if not self._warned:
                LOG.warning("在线状态上报失败（将重试）：%s", exc.message)
                self._warned = True
            return None

    def start(self):
        self._send(True)
        self._thread.start()

    def _run(self):
        while not self._stop.wait(self.interval):
            self._send(True)

    def stop(self):
        self._stop.set()
        if self._thread.ident is not None:
            self._thread.join(timeout=self.interval + 1)
        self._send(False)


class Worker:
    def __init__(self, client, store, runner, *, label, backend, model_name="",
                 poll_interval=2.0, retry_interval=2.0, presence_interval=5.0,
                 safety_margin=5.0, max_content=16000, once=False, max_tasks=None,
                 stop_event=None, workspace=None, requested_session_id=""):
        self.client = client
        self.store = store
        self.runner = runner
        self.label = label
        self.backend = backend
        self.model_name = model_name
        self.workspace = workspace
        self.requested_session_id = requested_session_id
        self._published_conversation = None
        self.poll_interval = poll_interval
        self.retry_interval = retry_interval
        self.presence_interval = presence_interval
        self.safety_margin = safety_margin
        self.max_content = max_content
        self.once = once
        self.max_tasks = max_tasks
        self.stop_event = stop_event or threading.Event()
        self.session_id = None
        self.pending = None
        self.presence = None
        self.processed = 0

    # -- identity ---------------------------------------------------------
    def ensure_identity(self):
        state = self.store.load()
        tree = state.get("tree") or {}
        token = tree.get("token")
        if token:
            self.client.token = token
            try:
                self._publish_runtime(state, initial=True)
                self.session_id = tree.get("session_id")
                LOG.info("复用 Tree 子节点身份 session_id=%s label=%s", self.session_id, tree.get("label"))
                self._load_pending(state)
                return
            except TreeAPIError as exc:
                if exc.status != 403:
                    raise
                LOG.warning("保存的 Tree 子节点凭据已失效，重新注册")
        reply = self.client.register(self.label)
        self.client.token = reply["token"]
        self.session_id = reply["session_id"]
        state["tree"] = {"session_id": self.session_id, "token": reply["token"], "label": self.label}
        self.store.save(state)
        LOG.info("已注册 Tree 子节点 session_id=%s label=%s", self.session_id, self.label)
        self._publish_runtime(state, initial=True)
        self._load_pending(state)

    def _publish_runtime(self, state, *, initial=False):
        conversation = None
        if self.workspace:
            saved = state.get("dsh") or {}
            previous_cwd = saved.get("cwd")
            same_workspace = previous_cwd and Path(previous_cwd).resolve() == Path(self.workspace).resolve()
            native_session = saved.get("session_id") if same_workspace else ""
            if initial and self.requested_session_id and self.requested_session_id != native_session:
                native_session = ""
            conversation = {"workspace": self.workspace, "session_id": native_session or ""}
            if native_session:
                metadata = conversation_metadata(native_session)
                if metadata.get("title"):
                    conversation.update(title=metadata["title"], preview="")
                elif metadata.get("preview"):
                    conversation["preview"] = metadata["preview"]
        if initial or conversation != self._published_conversation:
            kwargs = {"conversation": conversation} if conversation is not None else {}
            self.client.configure_runtime(self.backend, self.model_name, **kwargs)
            self._published_conversation = conversation

    def _load_pending(self, state):
        pending = state.get("pending_result")
        if isinstance(pending, dict) and pending.get("payload"):
            self.pending = pending
            LOG.info("从状态文件恢复未送达回包 task_id=%s stage=%s",
                     pending["payload"].get("task_id"), pending["payload"].get("stage"))

    # -- run --------------------------------------------------------------
    def run(self):
        self.ensure_identity()
        self.presence = Presence(self.client, interval=self.presence_interval)
        self.presence.start()
        LOG.info("子节点上线，开始领取任务（poll=%.1fs）", self.poll_interval)
        try:
            while not self.stop_event.is_set():
                if self.pending is not None:
                    self._flush_pending()
                    if self.pending is not None:
                        self.stop_event.wait(self.retry_interval)
                    continue
                if (self.store.load().get("dsh") or {}).get("desktop_native") is True:
                    break
                processed = self._run_next()
                if self.once:
                    return
                if not processed:
                    self.stop_event.wait(self.poll_interval)
                    continue
                if self.max_tasks is not None and self.processed >= self.max_tasks:
                    return
        finally:
            if self.presence is not None:
                self.presence.stop()
            LOG.info("子节点下线，共处理 %d 个任务", self.processed)

    def _run_next(self):
        guarded = getattr(self.runner, "guarded", False)
        issue = None
        if guarded:
            try:
                if not self.client.has_queued_work():
                    return False
                try:
                    self.runner.acquire_original()
                except AcpSessionBusy:
                    self.client.note_waiting_for_session()
                    return False
                except (AcpError, OSError) as exc:
                    issue = exc
            except TreeAPIError as exc:
                if exc.transient:
                    return False
                raise
        try:
            if self.stop_event.is_set():
                return False
            task = self._claim()
            if task is None:
                return False
            self._run_task(task, issue=issue)
            return True
        finally:
            if guarded:
                self.runner.release_original()

    def _claim(self):
        try:
            reply = self.client.claim()
        except TreeAPIError as exc:
            if exc.status == 403:
                LOG.warning("Tree 凭据已失效（服务端数据库可能已重置），重新注册身份")
                self.client.token = ""
                self.ensure_identity()
                return None
            if exc.transient:
                LOG.warning("领取任务暂不可用，将重试：%s", exc.message)
                self.stop_event.wait(self.poll_interval)
                return None
            raise
        task = reply.get("task")
        if task:
            LOG.info("领取任务 task_id=%s attempt=%s stage=%s 剩余=%.1fs/%.1fs",
                     task.get("task_id"), task.get("attempt"), task.get("stage"),
                     float(task.get("remaining_seconds") or 0), float(task.get("stage_remaining_seconds") or 0))
        return task

    def _run_task(self, task, *, issue=None):
        task_id = task.get("task_id")
        attempt = task.get("attempt")
        stage = task.get("stage")
        budget = float(task.get("hard_remaining_seconds", min(
            float(task.get("remaining_seconds") or 0),
            float(task.get("stage_remaining_seconds") or 0)))) - self.safety_margin
        if issue is not None:
            outcome_status, content = "failed", str(issue)
            elapsed = 0.0
        elif budget <= 1:
            outcome_status, content = "failed", "领取时已无足够剩余时间执行本阶段。"
            elapsed = 0.0
        else:
            LOG.info("开始执行 task_id=%s，预算 %.1fs", task_id, budget)
            started = time.monotonic()
            try:
                outcome = self.runner.run(task, budget)
                outcome_status, content = outcome.status, outcome.content
                elapsed = outcome.elapsed
                LOG.info("执行结束 task_id=%s status=%s stop=%s 用时=%.1fs",
                         task_id, outcome.status, outcome.stop_reason or "-", elapsed)
            except Exception as exc:  # noqa: BLE001 - a runner crash must still produce a result
                LOG.exception("执行任务失败 task_id=%s", task_id)
                outcome_status, content = "failed", f"适配器执行任务时出错：{exc}"
                elapsed = time.monotonic() - started
        content = (content or "").strip()[: self.max_content]
        if not content:
            outcome_status, content = "failed", "适配器未获得可回传的内容。"
        payload = {"task_id": task_id, "attempt": attempt, "stage": stage,
                   "status": outcome_status, "content": content}
        self.processed += 1
        self._park(payload, task.get("hard_deadline_at", task.get("overall_deadline_at")))
        self._flush_pending()
        if self.workspace:
            try:
                self._publish_runtime(self.store.load())
            except (OSError, TreeAPIError) as exc:
                LOG.warning("暂时无法上报 DSH 会话信息：%s", exc)

    # -- result delivery --------------------------------------------------
    def _park(self, payload, overall_deadline_at):
        self.pending = {"payload": payload,
                        "overall_deadline_at": overall_deadline_at,
                        "parked_at": time.time()}
        self.store.update(pending_result=self.pending)

    def _clear_pending(self):
        self.pending = None
        self.store.update(pending_result=None)

    def _flush_pending(self):
        while self.pending is not None and not self.stop_event.is_set():
            payload = self.pending["payload"]
            try:
                reply = self.client.result(payload["task_id"], payload["attempt"], payload["stage"],
                                           payload["status"], payload["content"])
            except TreeAPIError as exc:
                if exc.transient:
                    LOG.warning("回传暂不可用（保留产物，稍后重传）：%s", exc.message)
                    self.stop_event.wait(self.retry_interval)
                    continue
                LOG.error("回传被拒绝，放弃该回包：%s", exc.message)
                self._clear_pending()
                return
            status = reply.get("status")
            if status == "buffered":
                if reply.get("auto_retry") is True:
                    LOG.info("宿主已接管暂存回包 task_id=%s", payload["task_id"])
                    self._clear_pending()
                    return
                LOG.info("回包被缓冲，等待送达条件恢复后重传 task_id=%s stage=%s",
                         payload["task_id"], payload["stage"])
                self.stop_event.wait(self.retry_interval)
                continue
            LOG.info("回包已送达 task_id=%s stage=%s status=%s", payload["task_id"], payload["stage"], status)
            self._clear_pending()
            return
        if self.pending is not None:
            deadline = self.pending.get("overall_deadline_at")
            if deadline is not None and time.time() > float(deadline) + 30:
                LOG.error("回包超过总时限仍未送达，放弃 task_id=%s", self.pending["payload"]["task_id"])
                self._clear_pending()
