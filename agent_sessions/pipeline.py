"""Bounded inference for independent headless sessions. The caller owns all host writes."""
from collections import deque
from concurrent.futures import FIRST_COMPLETED, wait
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from time import monotonic, sleep, time
from threading import Condition
from urllib.error import HTTPError


@dataclass(frozen=True)
class Throttled:
    """Only a confirmed capacity rejection is safe to requeue."""
    retry_after: float = 0

    @classmethod
    def from_header(cls, value):
        if not value:
            return cls()
        try:
            return cls(max(0, int(value)))
        except ValueError:
            try:
                return cls(max(0, parsedate_to_datetime(value).timestamp() - time()))
            except (TypeError, ValueError, OverflowError):
                return cls()

    def delay(self, attempt):
        return max(self.retry_after, 2**attempt)


class RequestWindow:
    """FIFO admission for threads sharing a Python Harness model client.

    No model work is performed under the condition lock. Rejections shrink the
    window before releasing a slot, so new arrivals cannot race the cooldown.
    """
    def __init__(self, limit, *, cooldown=30):
        if type(limit) is not int or limit < 1:
            raise ValueError("AGENT_MODEL_CONCURRENCY must be positive")
        self.limit = limit
        self.cooldown = cooldown
        self.serial_until = self.resume_at = 0
        self.active = 0
        self.queue = deque()
        self.changed = Condition()

    def _enter(self, deadline):
        ticket = object()
        with self.changed:
            self.queue.append(ticket)
            try:
                while True:
                    now = monotonic()
                    if now >= deadline or self.resume_at >= deadline:
                        raise TimeoutError("no model slot within the remaining budget")
                    width = 1 if now < self.serial_until else self.limit
                    if self.queue[0] is ticket and now >= self.resume_at and self.active < width:
                        self.active += 1
                        return
                    wake_at = min(t for t in (deadline,self.resume_at,self.serial_until) if t > now)
                    self.changed.wait(wake_at-now)
            finally:
                self.queue.remove(ticket)
                self.changed.notify_all()

    def call(self, send, *, deadline, retries=2):
        for attempt in range(retries+1):
            self._enter(deadline)
            delay = None
            try:
                remaining = deadline-monotonic()
                if remaining <= 0:
                    raise TimeoutError("no remaining inference time")
                return send(remaining)
            except HTTPError as exc:
                if exc.code != 429:
                    raise
                delay = Throttled.from_header((exc.headers or {}).get("Retry-After")).delay(attempt)
                exc.close()
                if attempt == retries or monotonic()+delay >= deadline:
                    raise
            finally:
                with self.changed:
                    if delay is not None:
                        self.resume_at = max(self.resume_at,monotonic()+delay)
                        self.serial_until = self.resume_at+self.cooldown
                    self.active -= 1
                    self.changed.notify_all()


class InferencePipeline:
    """One scheduler per provider stream. At most one prepared job beyond active slots.

    prepare runs on the coordinator, never in a model process. Keep the same task,
    claim and request identity across retries. Never resubmit an ambiguous failure.
    """
    def __init__(self, executor, limit, *, retries=2, cooldown=30):
        if type(limit) is not int or limit < 1 or retries < 0 or cooldown < 0:
            raise ValueError("invalid pipeline limits")
        self.executor = executor
        self.limit = limit
        self.retries = retries
        self.cooldown = cooldown
        self.serial_until = self.resume_at = 0
        self.rejections = self.peak = 0

    def run(self, jobs, infer, *, deadline, prefetch=True):
        """Yield (key, result) in completion order. Input is (key, prepare_callable)."""
        waiting = deque()
        active = {}
        seen = set()
        source = iter(jobs)
        exhausted = False
        serial = monotonic() < self.serial_until
        while active or waiting or not exhausted:
            now = monotonic()
            if now >= deadline:
                raise TimeoutError("inference budget exhausted")
            width = 1 if serial else self.limit
            if not exhausted and not waiting and (len(active)<width or prefetch) and not any(
                    f.done() for f in active):
                try:
                    key, prepare = next(source)
                except StopIteration:
                    exhausted = True
                    continue
                if key in seen:
                    raise ValueError("duplicate inference key")
                seen.add(key)
                waiting.append((key, prepare(), 0))
                continue
            if waiting and len(active) < width and now >= self.resume_at and not any(f.done() for f in active):
                job = waiting.popleft()
                active[self.executor.submit(infer, job[1], deadline)] = job
                self.peak = max(self.peak,len(active))
                continue
            if not active:
                if waiting:
                    if self.resume_at >= deadline:
                        # Preserve completed siblings. Report blocked work without resubmitting it.
                        key, _, _ = waiting.popleft()
                        yield key, Throttled(self.resume_at-now)
                        continue
                    sleep(max(0,self.resume_at-now))
                continue
            done, _ = wait(active, timeout=deadline-now, return_when=FIRST_COMPLETED)
            finished = []
            for future in done:
                key, payload, attempt = active.pop(future)
                result = future.result()
                if isinstance(result, Throttled):
                    serial = True
                    self.rejections += 1
                    delay = result.delay(attempt)
                    self.resume_at = max(self.resume_at, monotonic()+delay)
                    self.serial_until = self.resume_at+self.cooldown
                    if attempt < self.retries and self.resume_at < deadline:
                        waiting.appendleft((key,payload,attempt+1))
                        continue
                finished.append((key,result))
            yield from finished


class BoardReader:
    """Single-session last-value cache. Never serve on a failed authorization check."""
    def __init__(self, request):
        self.request = request
        self.last = None

    def read(self, run_id, entry_id):
        args = dict(run_id=run_id,entry_id=entry_id)
        previous, self.last = self.last, None
        if previous and previous[0] == (run_id,entry_id):
            args["known_version"] = previous[1]["version"]
        item, = self.request(args)["items"]
        hit = item.get("unchanged",False)
        if hit:
            if item["version"] != args.get("known_version") or item["entry_id"] != entry_id:
                raise ValueError("invalid cache confirmation")
            item = previous[1]
        if item["privacy"] == 0:
            self.last = ((run_id,entry_id),dict(item))
        return item, hit
