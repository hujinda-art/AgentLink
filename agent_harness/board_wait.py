"""Bridge only a task's own Strict requests to asynchronous stage resumption."""
from .session_protocol import SessionConflict


class BoardWait:
    @staticmethod
    def init_wait(db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS board_task_waits(
                ref TEXT PRIMARY KEY, run_id TEXT, actor TEXT, task_id TEXT,
                attempt INTEGER, kind TEXT, enabled INTEGER DEFAULT 1, reply TEXT);
            CREATE INDEX IF NOT EXISTS task_wait_owner ON board_task_waits(task_id,attempt);
        """)

    @staticmethod
    def track(db, run, actor, kind, ref):
        # No actor or task identifiers supplied by the message author.
        db.execute("""INSERT OR IGNORE INTO board_task_waits(ref,run_id,actor,task_id,attempt,kind)
            SELECT ?,?,t.child_id,t.id,t.attempt,? FROM agent_tasks t
            JOIN board_tasks b ON b.task_id=t.id
            WHERE b.run_id=? AND t.child_id=? AND t.status IN ('running','overdue')""",
            (ref,run["id"],kind,run["id"],actor))

    def track_exchange(self, db, run, actor, entry, topic, needs_reply):
        if entry != topic:
            # request_wake already checked the topic and participants.
            db.execute("""UPDATE board_task_waits SET reply=? WHERE ref=? AND run_id=?
                AND actor<>? AND kind='exchange' AND reply IS NULL""",(entry,topic,run["id"],actor))
        if needs_reply:
            self.track(db,run,actor,"exchange",entry)

    def configure_wait(self, db, task, refs):
        if refs is None:
            return
        if not isinstance(refs,list) or len(refs)>32 or any(type(x)!=str or not x for x in refs):
            raise ValueError("board_refs 应为最多 32 个申请或提问 ID")
        rows = db.execute("SELECT ref FROM board_task_waits WHERE task_id=? AND attempt=? AND actor=?",
                          (task["id"],task["attempt"],task["child_id"])).fetchall()
        if not set(refs) <= {r[0] for r in rows}:
            raise SessionConflict("只能等待本任务当前尝试创建的黑板请求")
        db.executemany("UPDATE board_task_waits SET enabled=? WHERE ref=?",
                       [(int(r[0] in refs),r[0]) for r in rows])

    def _notice(self, db, run, row, now):
        ref,actor,kind = row["ref"],row["actor"],row["kind"]
        if not run or run["id"]!=row["run_id"]:
            return {"kind":"access_changed"}
        if kind=="exchange":
            try:
                self._visible(db,run,actor,ref)
                if not row["reply"]:
                    return None
                self._visible(db,run,actor,row["reply"])
            except PermissionError:
                return {"kind":"access_changed"}
            return dict(kind="board_reply",ref=row["reply"],conversation_id=ref)
        if kind=="help":
            h=db.execute("SELECT * FROM board_help WHERE entry=? AND owner=?",(ref,actor)).fetchone()
            if not h or h["state"]=="closed" or h["expires"]<=now:
                return {"kind":"help_closed","ref":ref}
            if h["state"]=="open":
                outcome = self.help_details(db,ref).get("matching")
                if outcome in ("answered","unmatched"):
                    return dict(kind="help_"+outcome,ref=ref)
                return None
            result=db.execute("""SELECT r.id FROM board_rooms r JOIN board_responses p ON p.room=r.id
                WHERE p.entry=? AND r.state='approved' AND r.expires_at>?""",(ref,now)).fetchone()
            return dict(kind="help_matched",ref=result[0],entry_id=ref) if result else dict(kind="access_changed")
        room=db.execute("SELECT * FROM board_rooms WHERE id=? AND requester=?",(ref,actor)).fetchone()
        if not room:
            return {"kind":"access_changed"}
        state=room["state"]
        if state in ("pending","approved") and room["expires_at"]<=now:
            state="expired"
        if state!="pending":
            return dict(kind="room_"+state,ref=ref)

    def task_notices(self, db, task, *, consume):
        rows=db.execute("""SELECT * FROM board_task_waits WHERE task_id=? AND attempt=?
            AND actor=? AND enabled=1""",(task["id"],task["attempt"],task["child_id"])).fetchall()
        if not rows:
            return []
        run=self.for_member(db,task["child_id"])
        now=self.host._clock()
        notices=[]
        for row in rows:
            info=self._notice(db,run,row,now)
            if info is None:
                continue
            notices.append(info)
            if consume:
                db.execute("DELETE FROM board_task_waits WHERE ref=?",(row["ref"],))
                if info.get("ref"):
                    db.execute("""UPDATE board_wakes SET taken=? WHERE run_id=? AND recipient=?
                        AND ref=? AND taken IS NULL AND kind IN ('decision','help_matched','exchange','help_answered','help_unmatched')""",
                        (now,row["run_id"],row["actor"],info["ref"]))
        return notices

    def resume_waiters(self, db, now):
        db.execute("""DELETE FROM board_task_waits WHERE NOT EXISTS (
            SELECT 1 FROM agent_tasks t WHERE t.id=board_task_waits.task_id
            AND t.child_id=board_task_waits.actor AND t.attempt=board_task_waits.attempt
            AND t.status IN ('running','overdue','waiting_subtask','resumable','suspended'))""")
        for task in db.execute("""SELECT DISTINCT t.* FROM board_task_waits w JOIN agent_tasks t
            ON t.id=w.task_id WHERE w.enabled=1 AND t.status='waiting_subtask'
            AND t.updates_after IS NOT NULL AND t.overall_deadline_at>?""",(now,)).fetchall():
            if self.task_notices(db,task,consume=False):
                db.execute("""UPDATE agent_tasks SET status='resumable',expires_at=? WHERE id=?""",
                           (now+self.host._queue_timeout,task["id"]))
