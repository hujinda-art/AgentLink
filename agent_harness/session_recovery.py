"""Durable delivery and recovery within SessionExchange's serialized transactions."""

import json
from collections import OrderedDict

from .session_protocol import ACTIVE_STATUSES, SessionConflict, _text
from .session_quota import QuotaRecovery


class SessionRecovery(QuotaRecovery):
    def _load_recovery(self, db, payload_type):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS agent_payloads (
                seq INTEGER PRIMARY KEY REFERENCES agent_session_events(seq),
                body TEXT NOT NULL, consumed_at REAL);
            CREATE TABLE IF NOT EXISTS agent_delivery_cursors (
                session_id TEXT PRIMARY KEY, cursor INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS agent_reply_fifo (
                position INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT UNIQUE NOT NULL,
                attempt INTEGER, stage INTEGER, receiver TEXT, status TEXT, content TEXT);
            CREATE TABLE IF NOT EXISTS agent_suspended_nodes (
                session_id TEXT PRIMARY KEY, reason TEXT NOT NULL, automatic INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS agent_pauses (
                task_id TEXT PRIMARY KEY, previous_status TEXT, paused_at REAL,
                reason TEXT, node_pause INTEGER);
            CREATE TABLE IF NOT EXISTS agent_delivery_version (baseline INTEGER NOT NULL);
            INSERT INTO agent_delivery_version
                SELECT coalesce(max(seq),0) FROM agent_session_events
                HAVING NOT EXISTS (SELECT 1 FROM agent_delivery_version);
        """)
        self._init_quota(db)
        # Only events predating the upgrade lack a durable envelope.
        self._inbox_baseline = db.execute("SELECT baseline FROM agent_delivery_version").fetchone()[0]
        self._inbox_acks.update(dict(db.execute("SELECT session_id,cursor FROM agent_delivery_cursors")))
        for r in db.execute("""SELECT e.*,p.consumed_at,d.entry_id,coalesce(v.body,p.body) AS body
                FROM agent_payloads p JOIN agent_session_events e USING(seq)
                LEFT JOIN board_delivery d USING(seq)
                LEFT JOIN board_versions v ON v.entry_id=d.entry_id AND v.version=1"""):
            self._content[r["seq"]] = payload_type(json.loads(r["body"]), r["session_id"], r["task_id"],
                                                   r["event"], r["created_at"], r["consumed_at"], r["entry_id"])
        for r in db.execute("""SELECT f.*,coalesce(p.body,f.content) AS reply FROM agent_reply_fifo f
                LEFT JOIN board_pending_replies p ON p.task_id=f.task_id ORDER BY f.position"""):
            key = r["task_id"], r["attempt"], r["stage"]
            self._result_outbox.setdefault(r["receiver"], OrderedDict())[key] = (r["status"], r["reply"])

    def _persist_delivery(self, db, staged):
        db.executemany("INSERT INTO agent_payloads(seq,body) VALUES (?,?)",
                       ((seq, json.dumps({"entry_id": p.entry_id} if p.entry_id else p.body, ensure_ascii=False)) for seq, p in staged.events.items()
                        if p.task or p.event == "graph_message"))
        db.executemany("INSERT OR REPLACE INTO agent_delivery_cursors VALUES (?,?)",
                       ((s, self._inbox_acks[s]) for s in staged.previous_cursors))
        db.executemany("DELETE FROM agent_reply_fifo WHERE task_id=? AND attempt=? AND stage=?", staged.discard)
        db.executemany("DELETE FROM board_pending_replies WHERE task_id=?", ((k[0],) for k in staged.discard))
        for key, (receiver, (status, content)) in staged.enqueue.items():
            if key in staged.discard:
                continue
            if self.board.task_run(db, key[0]):
                db.execute("INSERT INTO board_pending_replies VALUES (?,?)", (key[0], content))
                content = None
            db.execute("""INSERT INTO agent_reply_fifo(task_id,attempt,stage,receiver,status,content)
                          VALUES (?,?,?,?,?,?)""", (*key, receiver, status, content))

    def recover_unfinished(self):
        """Retain leases on running stages until their deadline. Never replay side effects on startup."""
        with self._transaction() as (db, staged):
            legacy = db.execute(f"""SELECT * FROM agent_tasks t WHERE status IN {ACTIVE_STATUSES}
                AND NOT EXISTS (SELECT 1 FROM agent_session_events e JOIN agent_payloads p USING(seq)
                                WHERE e.task_id=t.id AND e.session_id=t.child_id AND event='dispatched')""").fetchall()
            for task in legacy:
                db.execute("UPDATE agent_tasks SET status='interrupted', expires_at=NULL WHERE id=?", (task["id"],))
            for task in legacy:
                self._task_event(db, staged, task, "interrupted")
            staged.released.update(self._result_outbox)
            self._expire(db, staged)

    def _pause(self, db, staged, task, reason, *, node=False, blocked=False):
        if task["status"] == "suspended":
            return
        if task["status"] not in ("running", "overdue", "queued", "resumable", "waiting_subtask"):
            raise SessionConflict("当前任务不可暂停")
        if blocked:
            db.execute("UPDATE agent_tasks SET overall_deadline_at=? WHERE id=?",
                       (self._clock() + self._task_timeout, task["id"]))
        db.execute("DELETE FROM board_waits WHERE task=?", (task["id"],))
        db.execute("INSERT INTO agent_pauses VALUES (?,?,?,?,?)",
                   (task["id"], task["status"], self._clock(), reason, node))
        db.execute("UPDATE agent_tasks SET status='suspended',expires_at=NULL WHERE id=?", (task["id"],))
        self._task_event(db, staged, task, "suspended", {"reason": reason})

    def _resume(self, db, staged, task):
        if task["status"] != "suspended":
            raise SessionConflict("只能恢复尚未接管的暂停任务")
        now = self._clock()
        pause = db.execute("SELECT * FROM agent_pauses WHERE task_id=?", (task["id"],)).fetchone()
        status = "resumable" if pause["previous_status"] != "queued" else "queued"
        # A new stage fences the previous writer. Keep the attempt and all its descendants.
        deadline = task["overall_deadline_at"] + max(0, now - pause["paused_at"])
        db.execute("""UPDATE agent_tasks SET status=?, expires_at=?, overall_deadline_at=?,
                      wait_reason=NULL,alert_seq=NULL,paused_seconds=paused_seconds+? WHERE id=?""",
                   (status, now + self._queue_timeout, deadline, max(0, now - pause["paused_at"]), task["id"]))
        db.execute("DELETE FROM agent_pauses WHERE task_id=?", (task["id"],))
        self.board.defer_queue(db,task["child_id"],now)
        self._task_event(db, staged, task, "requeued", {"reason": pause["reason"]})

    def _pause_node(self, db, staged, session, reason, automatic, reset_at=None):
        if reason == "usage_limit_exceeded":
            self._schedule_quota(db, session, reset_at)
        else:
            db.execute("DELETE FROM agent_quota_probes WHERE session_id=?", (session,))
        db.execute("INSERT OR REPLACE INTO agent_suspended_nodes VALUES (?,?,?)", (session, reason, automatic))
        for task in db.execute("""SELECT * FROM agent_tasks WHERE child_id=?
                AND status IN ('running','overdue','queued','resumable','waiting_subtask')""", (session,)).fetchall():
            if automatic and self._clock() >= task["overall_deadline_at"] + task["grace_seconds"]:
                continue
            self._pause(db, staged, task, reason, node=True)

    def _resume_node(self, db, staged, session, *, trial=False):
        if not trial:
            db.execute("DELETE FROM agent_quota_probes WHERE session_id=?", (session,))
        db.execute("DELETE FROM agent_suspended_nodes WHERE session_id=?", (session,))
        for task in db.execute("""SELECT t.* FROM agent_tasks t JOIN agent_pauses p ON p.task_id=t.id
                WHERE t.child_id=? AND t.status='suspended' AND p.node_pause=1""", (session,)).fetchall():
            self._resume(db, staged, task)

    def _check_workers(self, db, staged):
        # Unknown workers (no lease protocol) are not evidence of a disconnection.
        for row in db.execute("""SELECT DISTINCT t.child_id FROM agent_tasks t
                JOIN agent_session_workers w ON w.session_id=t.child_id
                WHERE t.status IN ('running','overdue','queued','resumable','waiting_subtask')""").fetchall():
            child = row[0]
            if self._presence(db, child)["status"] == "offline":
                self._pause_node(db, staged, child, "worker_offline", True)

    @staticmethod
    def _paused_tasks(db, session):
        return [dict(row) for row in db.execute(
            """SELECT p.task_id,p.reason,p.paused_at,t.status,t.parent_id,t.child_id
               FROM agent_pauses p JOIN agent_tasks t ON t.id=p.task_id
               WHERE t.parent_id=? OR t.child_id=? ORDER BY p.paused_at""", (session, session))]

    def node_control(self, token, action, reason=""):
        with self._transaction() as (db, staged):
            session = self._session(db, token)
            self.board.guard(db, session)
            self._expire(db, staged)
            if action == "suspend":
                self._pause_node(db, staged, session, _text(reason, "reason", limit=512), False)
            elif action == "resume":
                self._resume_node(db, staged, session)
            else:
                raise ValueError("action 必须为 suspend 或 resume")
            return {"presence": self._presence(db, session)}

    def task_control(self, token, task_id, action, reason="", output="", *, seconds=None, alert_seq=None):
        with self._transaction() as (db, staged):
            self.board.guard(db, self._session(db, token))
            self._expire(db, staged)
            task = self._get_task(db, token, task_id, "parent_id")
            if action == "extend":
                return self._grant_time(db, staged, task, seconds, alert_seq)
            if task["status"] == "overall_timeout" and action in ("takeover", "inspect"):
                view = self._task_view(db, task["parent_id"], task, False, staged)
                return {"task_id": task_id, "status": "overall_timeout", "read_only": True,
                        "subtask_results": (view["result"] or {}).get("subtask_results", [])}
            if action == "takeover" and task["status"] == "overdue":
                self._pause(db, staged, task, "takeover")
                task = self._get_task(db, token, task_id, "parent_id")
            if action == "suspend":
                self._pause(db, staged, task, _text(reason, "reason", limit=512))
            elif action == "resume":
                if self._presence(db, task["child_id"])["status"] in ("offline", "suspended"):
                    raise SessionConflict("请先让执行节点恢复在线")
                self._resume(db, staged, task)
            elif action in ("takeover", "inspect", "finish"):
                return self._takeover(db, staged, task, action, output)
            else:
                raise ValueError("未知恢复动作")
            return {"task_id": task_id, "status": db.execute(
                "SELECT status FROM agent_tasks WHERE id=?", (task_id,)).fetchone()[0]}

    def _takeover(self, db, staged, task, action, output):
        # Transfer responsibility for aggregation only. Never grant another session's token or routes.
        key = task["id"]
        if task["status"] == "suspended" and action == "takeover":
            db.execute("UPDATE agent_tasks SET status='taken_over' WHERE id=?", (key,))
            self._task_event(db, staged, task, "taken_over")
        elif task["status"] != "taken_over":
            raise SessionConflict("只能接管已暂停的直属任务，查看或汇总前请先接管")
        results = self._subtask_results(db, task, takeover=True)
        pending = db.execute(f"""SELECT 1 FROM agent_subtasks s JOIN agent_tasks t ON t.id=s.task_id
            WHERE s.upstream_id=? AND s.upstream_attempt=? AND t.status IN {ACTIVE_STATUSES}""",
            (key, task["attempt"])).fetchone()
        if action == "finish":
            if pending:
                raise SessionConflict("仍有未结束的子任务，请先读取后续结果")
            output = _text(output, "output")
            db.execute("UPDATE agent_tasks SET status='completed',expires_at=NULL WHERE id=?", (key,))
            self._task_event(db, staged, task, "completed", {"output": output, "taken_over_by": task["parent_id"]})
            return {"task_id": key, "status": "completed"}
        # Copy to the takeover view before releasing slots; active dependency protection
        # retains every copy for repeat reads until explicit completion.
        for item in results:
            child = db.execute("SELECT * FROM agent_tasks WHERE id=?", (item["task_id"],)).fetchone()
            self._task_view(db, task["child_id"], child, True, staged)
        return {"task_id": key, "status": "taken_over", "instruction": self._task_material(db, task),
                "subtask_results": results, "can_finish": not pending}


    def report_quota(self, token, task_id, attempt, stage, reset_at=None):
        """A native error may precede claim. Reject stale wake tokens and late retries."""
        with self._transaction() as (db, staged):
            self._expire(db, staged)
            task = self._get_task(db, token, task_id, "child_id")
            if type(attempt) is not int or type(stage) is not int:
                raise ValueError("需要有效阶段")
            expected = {"task_id": task_id, "attempt": attempt, "stage": stage}
            if task["status"] in ("running", "overdue"):
                self._result_task(db, token, task_id, attempt, stage)
            elif self._pending_stage(db, task["child_id"]) != expected:
                raise SessionConflict("原唤醒已失效")
            else:
                # Pre-claim failures retain the same task stage. Consume the failed wake once.
                db.execute("""UPDATE codex_tree_wakes SET error='usage_limit_exceeded'
                              WHERE task_id=? AND attempt=? AND stage=?""", (task_id, attempt, stage))
            self._pause_node(db, staged, task["child_id"], "usage_limit_exceeded", False, reset_at)
            return {"task_id": task_id, "status": "suspended"}
