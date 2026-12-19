from dataclasses import dataclass
from queue import Empty, Queue
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

from agentlink.host.model import ModelError
from agentlink.host.sessions import RESULT_EVENTS

from .client import SessionRequestError


SESSION_ERRORS = (ModelError, SessionRequestError, OSError, ValueError)
MAX_CLARIFICATION_ATTEMPTS = 3


@dataclass
class ClarificationRetry:
    event: dict
    attempts: int
    retry_at: float


class WorkerPresence:
    def __init__(self, client, *, interval=5):
        self._client = client
        self._lease = uuid4().hex
        self._interval = interval
        self._stop = Event()
        self._thread = Thread(target=self._heartbeat, daemon=True)

    def _update(self, active):
        self._client.request("/presence", {"lease": self._lease, "active": active}, timeout=2)

    def __enter__(self):
        self._update(True)
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join(timeout=2.5)
        try:
            self._update(False)
        except SESSION_ERRORS:
            # A disconnected worker's lease expires on the host.
            pass

    def _heartbeat(self):
        while not self._stop.wait(self._interval):
            try:
                self._update(True)
            except SESSION_ERRORS:
                continue


class SessionRuntime:
    """Receive independently of model calls and consume at stage boundaries."""

    def __init__(self, agent, show, *, interval=0.5):
        self.agent = agent
        self.show = show
        self.interval = interval
        self._stop = Event()
        self._received = Queue(maxsize=1)
        self._threads = []
        self._presence = WorkerPresence(agent.client)

    def __enter__(self):
        cursor = self.agent.client.request("/flow", {})["after"]
        self._presence.__enter__()
        self._threads = [
            Thread(target=self._receive, args=(cursor,), daemon=True),
            Thread(target=self._run, daemon=True),
        ]
        for thread in self._threads:
            thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=1)
        self._presence.__exit__()

    def _receive(self, cursor):
        error = None
        while not self._stop.is_set():
            if not self._received.full():
                try:
                    snapshot = self.agent.client.request(f"/inbox?after={cursor}")
                    self._received.put_nowait(snapshot)
                    cursor = snapshot["next_cursor"]
                    error = None
                except SESSION_ERRORS as exc:
                    message = f"后台收件暂不可用，将重试。{exc}"
                    if message != error:
                        self.show(message)
                    error = message
            self._stop.wait(self.interval)

    def _run(self):
        signal = "ready"
        last_step = None
        acknowledged = 0
        retries = {}
        while not self._stop.is_set():
            try:
                snapshot = self._received.get(timeout=self.interval)
            except Empty:
                continue
            current_signal = snapshot["parent_signal"]
            if current_signal != signal:
                self.show(f"上级收件箱 {current_signal}。")
                signal = current_signal
            session_id = snapshot["session_id"]
            for event in snapshot["events"]:
                if self._stop.is_set():
                    return
                try:
                    self._resume(event, session_id)
                except SESSION_ERRORS as exc:
                    if event["event"] == "needs_clarification" and event["parent_id"] == session_id:
                        retries[event["seq"]] = ClarificationRetry(event, 1, monotonic() + self.interval)
                        self.show(f"任务 {event['task_id']} 的澄清暂未处理，将重试。{exc}")
                        continue
                    self.show(f"任务 {event['task_id']} 自动续跑失败。{exc}")
                if event["parent_id"] == session_id and event["event"] in RESULT_EVENTS:
                    if retries:
                        if not self._acknowledge(event_seq=event["seq"]):
                            return
                    elif not self._acknowledge(after=event["seq"]):
                        return
                    else:
                        acknowledged = event["seq"]
            if not self._retry_clarifications(retries, session_id):
                return
            if not retries and acknowledged < snapshot["next_cursor"]:
                if not self._acknowledge(after=snapshot["next_cursor"]):
                    return
                acknowledged = snapshot["next_cursor"]
            try:
                step = self.agent.step(received=snapshot)
                if step["task"] is not None:
                    state = (step["task"], step["status"])
                    if state != last_step:
                        self.show({"task_id": state[0], "status": state[1]})
                    last_step = state
            except SESSION_ERRORS as exc:
                state = ("error", str(exc))
                if state != last_step:
                    self.show(f"后台领取或回传暂不可用，将重试。{exc}")
                last_step = state

    def _resume(self, event, session_id):
        outcome = self.agent.resume(event, session_id)
        if outcome:
            self.show(outcome)

    def _retry_clarifications(self, retries, session_id):
        for seq, retry in list(retries.items()):
            if self._stop.is_set():
                return False
            if retry.retry_at > monotonic():
                continue
            task_id = retry.event["task_id"]
            try:
                current = self.agent.client.request("/task-status", {"task_id": task_id})
                if current["status"] == "needs_clarification" and current["result_seq"] == seq:
                    self._resume(retry.event, session_id)
            except SESSION_ERRORS:
                retry.attempts += 1
                if retry.attempts < MAX_CLARIFICATION_ATTEMPTS:
                    retry.retry_at = monotonic() + self.interval * retry.attempts
                    continue
                question = (retry.event.get("content") or {}).get("question", "请查看任务的当前澄清问题。")
                self.show({"task_id": task_id, "status": "clarification_requires_user", "question": question,
                           "progress": f"自动澄清未能完成。如任务仍在等待，请用 /clarify {task_id} 补充信息。"})
            if not self._acknowledge(event_seq=seq):
                return False
            del retries[seq]
        return True

    def _acknowledge(self, **data):
        warned = False
        while not self._stop.is_set():
            try:
                self.agent.client.request("/flow", data)
                return True
            except SESSION_ERRORS as exc:
                if not warned:
                    self.show(f"确认收件暂不可用，将重试。{exc}")
                    warned = True
                self._stop.wait(self.interval)
        return False
