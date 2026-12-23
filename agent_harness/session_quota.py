"""Quota probes use host time. Only real tasks can verify a fallback trial."""

from uuid import uuid4

from .session_protocol import SessionConflict, _text
from .session_topology import topology_of


def reset_time(value, now):
    if type(value) in (float, int) and now < value < 253402300800:
        return value
    return None


def codex_limits(reply, now):
    """Return (available, reset_at). Unknown is distinct from a free window."""
    limits = reply.get("rateLimits") if isinstance(reply, dict) else None
    if not isinstance(limits, dict):
        return None, None
    limited = (reply.get("ordinaryUsageAllowed") is False or limits.get("spendControlReached") is True
               or limits.get("rateLimitReachedType"))
    windows = [limits[k] for k in ("primary", "secondary") if limits.get(k) is not None]
    blocked = []
    valid = bool(windows)
    for window in windows:
        used = window.get("usedPercent") if isinstance(window, dict) else None
        if type(used) not in (float, int) or not 0 <= used <= 100:
            valid = False
        elif used >= 100:
            blocked.append(reset_time(window.get("resetsAt"), now))
    if blocked or limited:
        return False, max(filter(None, blocked), default=None)
    return (True if valid or reply.get("ordinaryUsageAllowed") is True else None), None


def delay(attempt):
    return min(1800, 60 * 2 ** min(attempt, 5))


class QuotaRecovery:
    def _init_quota(self, db):
        db.execute("""CREATE TABLE IF NOT EXISTS agent_quota_probes (
            session_id TEXT PRIMARY KEY, generation TEXT NOT NULL, phase TEXT NOT NULL,
            attempts INTEGER NOT NULL, next_probe_at REAL, trial_after REAL,
            reset_at REAL, checked_at REAL)""")
        for row in db.execute("""SELECT session_id FROM agent_suspended_nodes
                WHERE reason='usage_limit_exceeded' AND session_id NOT IN
                (SELECT session_id FROM agent_quota_probes)""").fetchall():
            self._schedule_quota(db, row[0])

    def _schedule_quota(self, db, session, reset_at=None):
        now = self._clock()
        reset = reset_time(reset_at, now)
        prior = self._probe_view(db, session)
        if prior and prior["phase"] != "trial":
            return
        attempts = prior["attempts"] + 1 if prior else 0
        trial = reset or now + delay(attempts)
        codex = db.execute("SELECT 1 FROM codex_tree_sessions WHERE session_id=?", (session,)).fetchone()
        due = now if codex and not reset else trial
        db.execute("""INSERT OR REPLACE INTO agent_quota_probes
            VALUES (?,?,?,?,?,?,?,NULL)""",
            (session, uuid4().hex, "limited" if reset else "scheduled", attempts, due, trial, reset))

    @staticmethod
    def _probe_view(db, session):
        row = db.execute("""SELECT phase,attempts,next_probe_at,reset_at,checked_at
            FROM agent_quota_probes WHERE session_id=?""", (session,)).fetchone()
        return dict(row) if row else None

    def request_recovery_probe(self, token, session_id):
        target = _text(session_id, "session_id", limit=128)
        with self._transaction() as (db, _):
            caller = self._session(db, token)
            self.board.guard(db, caller)
            group = self._session_tree(db, caller)
            graph = group["graph_id"] if group else None
            mode = topology_of(graph)
            manager = (mode == "hybrid" and group["manager_id"] == caller
                       and self._session_tree(db, target) == group)
            parent = mode != "graph" and db.execute("""SELECT 1 FROM agent_bindings b
                WHERE b.active=1 AND b.parent_id=? AND b.child_id=? AND b.graph_id IS ?
                AND NOT EXISTS (SELECT 1 FROM agent_bindings r WHERE r.active=1
                    AND r.parent_id=b.child_id AND r.child_id=b.parent_id)""",
                (caller, target, graph)).fetchone()
            if not (manager or parent):
                raise SessionConflict("仅直属上级或同组 Hybrid 管理员可请求恢复探测")
            # An explicit request may advance a native read, never a business retry.
            now = self._clock()
            db.execute("""UPDATE agent_quota_probes SET next_probe_at=?
                WHERE session_id=? AND next_probe_at>? AND reset_at IS NOT NULL
                AND (checked_at IS NULL OR checked_at<=?)
                AND session_id IN (SELECT session_id FROM codex_tree_sessions)""",
                (now, target, now, now - 60))
            return {"session_id": target, "presence": self._presence(db, target)}

    def probe_quotas(self, read_codex):
        """Called by the single host timer. Keep native I/O outside the SQLite write lock."""
        with self._connect() as db:
            due = db.execute("""SELECT q.*, c.session_id AS codex FROM agent_quota_probes q
                LEFT JOIN codex_tree_sessions c USING(session_id) WHERE next_probe_at<=?""",
                (self._clock(),)).fetchall()
        if not due:
            return
        available, reset = None, None
        if any(r["codex"] for r in due):
            available, reset = codex_limits(read_codex(), self._clock())
        with self._transaction() as (db, staged):
            now = self._clock()
            for row in due:
                session = row["session_id"]
                if not db.execute("""SELECT 1 FROM agent_quota_probes JOIN agent_suspended_nodes
                        USING(session_id) WHERE session_id=? AND generation=? AND next_probe_at<=?
                        AND reason='usage_limit_exceeded'""", (session, row["generation"], now)).fetchone():
                    continue
                ok, until = (available, reset) if row["codex"] else (None, None)
                attempts = row["attempts"]
                known = until or reset_time(row["reset_at"], now)
                if ok is False:
                    attempts += 1
                    due_at = known or now + delay(attempts)
                    phase = "limited"
                elif (known or now < row["trial_after"]) and not (ok and row["reset_at"]):
                    due_at = known or row["trial_after"]
                    phase = "limited" if known else "backoff"
                else:
                    self._resume_node(db, staged, session, trial=ok is None)
                    if ok is True:
                        continue
                    due_at, phase = None, "trial"
                db.execute("""UPDATE agent_quota_probes SET phase=?,attempts=?,next_probe_at=?,
                    trial_after=?,reset_at=?,checked_at=? WHERE session_id=?""",
                    (phase, attempts, due_at, due_at, known, now, session))
