"""Deadline policy for independent session tasks. All changes run in the exchange transaction."""

from .session_protocol import SessionConflict


class SessionDeadlines:
    def _deadline_view(self, db, task):
        now = self._clock()
        hard = task["overall_deadline_at"] + task["grace_seconds"]
        alert = db.execute("SELECT event FROM agent_session_events WHERE seq=?", (task["alert_seq"],)).fetchone()
        # An adapter heartbeat says nothing about a model turn. Only report observable activity.
        last = db.execute("""SELECT max(created_at) FROM agent_session_events
            WHERE task_id=? AND session_id=? AND event IN ('task_message','extension_requested')""",
            (task["id"], task["parent_id"])).fetchone()[0]
        return {"hard_deadline_at": hard, "hard_remaining_seconds": max(0, hard - now),
                "stage_deadline_at": task["expires_at"] if task["status"] in ("running", "overdue") else None,
                "alert": alert[0] if alert else None, "alert_seq": task["alert_seq"],
                "last_child_message_at": last, "worker_presence": self._presence(db, task["child_id"])}

    def _execution_deadline(self, db, staged, task, now, expired):
        """A warning never closes dependencies, releases the writer or renews a budget."""
        status = task["status"]
        if status not in ("running", "overdue", "waiting_subtask", "extension_requested", "resumable"):
            return False
        total = task["overall_deadline_at"]
        hard = total + task["grace_seconds"]
        if status in ("resumable", "extension_requested") and task["expires_at"] <= now and task["expires_at"] < hard:
            expired.append((task, "queue_timeout" if status == "resumable" else "extension_timeout"))
            return True
        if now >= hard:
            expired.append((task, "overall_timeout"))
            return True
        level = "budget_exhausted" if now >= total else "overdue"
        if task["alert_seq"] and db.execute(
                "SELECT 1 FROM agent_session_events WHERE seq=? AND event=?", (task["alert_seq"], level)
        ).fetchone():
            return True
        notice = {"attempt": task["attempt"], "stage": task["stage"], "overall_deadline_at": total,
                  "hard_deadline_at": hard, "hard_remaining_seconds": hard - now}
        seq = self._notify(db, staged, task["parent_id"], level, task["id"], notice)
        self._notify(db, staged, task["child_id"], level, task["id"], notice)
        db.execute("""UPDATE agent_tasks SET alert_seq=?,
                   status=CASE WHEN status='running' THEN 'overdue' ELSE status END WHERE id=?""",
                   (seq, task["id"]))
        self._wake_for_update(db, task["parent_id"], task["id"], seq)
        return True

    def _grant_time(self, db, staged, task, seconds, alert_seq):
        if type(seconds) is not int or not 1 <= seconds <= self._max_task_timeout:
            raise ValueError("seconds 必须为总预算上限范围内的正整数")
        if (task["status"] != "overdue" or type(alert_seq) is not int or task["alert_seq"] != alert_seq):
            raise SessionConflict("请先查询最新的软超时事件，不能重复使用旧提醒")
        now = self._clock()
        cap = task["created_at"] + task["paused_seconds"] + self._max_task_timeout
        parent = db.execute("""SELECT t.overall_deadline_at FROM agent_subtasks s
                               JOIN agent_tasks t ON s.upstream_id=t.id WHERE s.task_id=?""",
                            (task["id"],)).fetchone()
        if parent:
            cap = min(cap, parent[0])
        deadline = min(now + seconds, cap)
        if deadline <= now:
            raise SessionConflict("上游预算或任务总时限上限不足")
        total = max(task["overall_deadline_at"], deadline)
        db.execute("""UPDATE agent_tasks SET status='running',expires_at=?,overall_deadline_at=?,alert_seq=NULL
                      WHERE id=?""", (deadline, total, task["id"]))
        reply = {"task_id": task["id"], "status": "running", "deadline": deadline,
                 "overall_deadline_at": total, "hard_deadline_at": total + task["grace_seconds"]}
        self._task_event(db, staged, task, "time_granted", reply)
        return reply

    def _timeout_evidence(self, db, staged, task):
        # Keep only direct deliverables, never another session's messages or credentials.
        results = []
        for row in db.execute("""SELECT t.id,t.child_id,t.status,t.delivery_policy,e.seq FROM agent_subtasks s
                JOIN agent_tasks t ON t.id=s.task_id
                LEFT JOIN agent_session_events e ON e.seq=(SELECT max(seq) FROM agent_session_events
                    WHERE task_id=t.id AND session_id=t.parent_id AND event=t.status)
                WHERE s.upstream_id=? AND s.upstream_attempt=? AND t.status IN ('completed','buffered')
                ORDER BY t.created_at,t.rowid""", (task["id"], task["attempt"])):
            if row["delivery_policy"] == "private":
                continue
            content = self._payload(row["seq"])
            if row["seq"] in staged.events:
                content = staged.events[row["seq"]].body
            if row["status"] == "buffered":
                fifo = db.execute("SELECT coalesce(p.body,f.content) FROM agent_reply_fifo f LEFT JOIN board_pending_replies p USING(task_id) WHERE f.task_id=? AND f.status='completed'",
                                  (row["id"],)).fetchone()
                content = {"output": fifo[0]} if fifo else None
            if content and "output" in content:
                results.append({"task_id": row["id"], "child_id": row["child_id"], "content": content})
        return {"subtask_results": results} if results else None
