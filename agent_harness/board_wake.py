"""Strict wake requests carry references only. Native clients claim them in their original queue."""
import json
from uuid import uuid4


from .board_wait import BoardWait


class BoardWake(BoardWait):
    @staticmethod
    def init_wakes(db):
        BoardWait.init_wait(db)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS board_mutes(run_id TEXT, sender TEXT, recipient TEXT,
                PRIMARY KEY(run_id,sender,recipient));
            CREATE TABLE IF NOT EXISTS board_wakes(id TEXT PRIMARY KEY, run_id TEXT,
                sender TEXT, recipient TEXT, kind TEXT, ref TEXT, priority INTEGER,
                created REAL, taken REAL, topic TEXT, needs_reply INTEGER);
            CREATE INDEX IF NOT EXISTS wake_pending ON board_wakes(run_id,recipient,taken,priority);
            CREATE INDEX IF NOT EXISTS wake_topic ON board_wakes(run_id,topic);
            CREATE TABLE IF NOT EXISTS board_read_only_exchanges(
                entry_id TEXT PRIMARY KEY REFERENCES board_entries(id));
            CREATE TABLE IF NOT EXISTS board_queue_receipts(
                thread TEXT NOT NULL, task_id TEXT NOT NULL, recipient TEXT NOT NULL,
                submission TEXT PRIMARY KEY, client_id TEXT NOT NULL, prompt TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS board_receipts_by_thread ON board_queue_receipts(thread);
            CREATE TABLE IF NOT EXISTS board_native_wakes(task_id TEXT,attempt INTEGER,stage INTEGER,
                submission_id TEXT,turn_id TEXT,error TEXT,generation INTEGER DEFAULT 0,
                PRIMARY KEY(task_id,attempt,stage));
        """)

    def muted(self, db, run, sender, recipient):
        return bool(db.execute("SELECT 1 FROM board_mutes WHERE run_id=? AND sender=? AND recipient=?",
                               (run["id"],sender,recipient)).fetchone())

    def schedule(self, db, run, sender, recipient, kind, ref, wake="request", topic=None, reply=False):
        if not recipient or sender == recipient or wake == "none":
            return False
        if kind in ("exchange","result","extension") and self.muted(db,run,sender,recipient):
            return False
        now = self.host._clock()
        if topic and db.execute("SELECT count(*) FROM board_wakes WHERE run_id=? AND topic=? AND recipient=?",
                                (run["id"],topic,recipient)).fetchone()[0] >= 6:
            return False
        db.execute("INSERT INTO board_wakes VALUES (?,?,?,?,?,?,?,?,NULL,?,?)",
                   ("board-"+uuid4().hex,run["id"],sender,recipient,kind,ref,int(wake=="urgent"),now,topic,int(reply)))
        return True

    def request_wake(self, db, run, actor, entry, data):
        mode = data.get("wake")
        reply = data.get("requires_reply", False)
        if type(reply) is not bool or mode not in (None,"none","request","urgent"):
            raise ValueError("无效的唤醒策略")
        if data.get("section") != "exchange":
            if mode not in (None,"none") or reply or data.get("wake_targets") or data.get("conversation_id"):
                raise ValueError("仅交流区支持指定唤醒")
            return
        # Only an explicit exchange lock identifies what a legacy reply answers.
        # Never infer a topic merely from the author or current room.
        topic = data.get("conversation_id")
        if not topic and not reply:
            current = self.exchanging(db, actor)
            if current:
                topic = current["entry"]
        topic = topic or entry
        if not isinstance(topic,str) or len(topic)>64:
            raise ValueError("话题编号无效")
        if topic != entry:
            original = self._visible(db,run,actor,topic)
            if original["section"] != "exchange" or original["scope"] != data["scope"] or (
                    original["target"] != data["target_id"] if data["scope"] == "room" else
                    {original["author"], original["target"]} != {actor,data["target_id"]}):
                raise PermissionError("话题不在当前交流范围")
        targets = data.get("wake_targets")
        if targets is None:
            targets = [data["target_id"]] if data["scope"]=="direct" else []
        if not isinstance(targets,list) or len(targets)>32 or not all(isinstance(x,str) for x in targets):
            raise ValueError("请选择唤醒对象")
        if (mode in ("request","urgent") or reply) and not targets and mode != "none":
            raise ValueError("讨论区须指定唤醒对象")
        self.track_exchange(db,run,actor,entry,topic,reply)
        # Retain intent even for silent replies or reminders removed before claim.
        if not reply:
            db.execute("INSERT INTO board_read_only_exchanges VALUES(?)", (entry,))
        for target in set(targets):
            if target == actor or not db.execute("SELECT 1 FROM board_readers WHERE entry_id=? AND reader=?",
                                                 (entry,target)).fetchone():
                raise PermissionError("只能唤醒有权阅读的其他成员")
            self.schedule(db,run,actor,target,"exchange",entry,mode or ("request" if reply else "none"),topic,reply)

    def relevant(self, db, run, actor, row):
        kind, ref = row["kind"], row["ref"]
        if kind in ("exchange","result","extension") and self.muted(db,run,row["sender"],actor):
            return False
        if kind == "exchange":
            try:
                entry = self._visible(db,run,actor,ref)
            except PermissionError:
                return False
            return db.execute("SELECT 1 FROM board_readers WHERE entry_id=? AND reader=? AND seen<?",
                              (ref,actor,entry["version"])).fetchone()
        if kind=="publication_review":
            return (actor==run["admin"] and self.options(db,run)["moderation"] and db.execute(
                """SELECT 1 FROM board_moderation m JOIN board_entries e ON m.entry=e.id
                   WHERE m.run_id=? AND e.id=? AND e.author<>? AND e.state='pending'""",
                (run["id"],ref,actor)).fetchone())
        if kind in ("help","help_answered","help_unmatched"):
            h = db.execute("""SELECT * FROM board_help JOIN board_matching USING(entry)
                WHERE entry=? AND run_id=? AND state='open' AND expires>?""",
                (ref,run["id"],self.host._clock())).fetchone()
            if not h:
                return False
            if kind!="help":
                return h["owner"]==actor and kind=="help_"+h["outcome"]
            return (h["outcome"]=="searching" and self.eligible(db,h,actor)
                    and self.help_score(db,run,actor,set(json.loads(h["tags"])),max(0,h["wave"]-1))
                    and db.execute("""SELECT 1 FROM board_readers WHERE entry_id=? AND reader=? AND seen=0
                        AND NOT EXISTS (SELECT 1 FROM board_feedback WHERE entry=? AND actor=?)""",
                        (ref,actor,ref,actor)).fetchone())
        if kind=="help_matched":
            return db.execute("""SELECT 1 FROM board_responses p JOIN board_rooms r ON r.id=p.room
                JOIN board_help h ON p.entry=h.entry WHERE r.run_id=? AND r.id=? AND r.state='approved'
                AND h.owner=? AND r.expires_at>? AND h.state='matched'""",
                (run["id"],ref,actor,self.host._clock())).fetchone()
        if kind == "review":
            return run["admin"] == actor and any(c["change_id"]==ref and c["can_review"]
                                                  for c in self.changes(db,run,actor))
        if kind == "room_review":
            return run["admin"] == actor and any(c["room_id"]==ref and c["can_review"] and c["state"]=="pending"
                                                  for c in self._rooms(db,run,actor))
        if kind in ("result","extension"):
            return db.execute("""SELECT 1 FROM agent_tasks t JOIN agent_session_events e
                ON e.task_id=t.id AND e.event=t.status WHERE t.id=? AND t.parent_id=? AND e.session_id=?
                AND e.seq>? AND NOT EXISTS (SELECT 1 FROM agent_event_acks WHERE seq=e.seq)""",
                (ref,actor,actor,self.host._inbox_acks.get(actor,0))).fetchone()
        return kind == "decision"

    def describe_wake(self, db, actor, row):
        notice = {"kind":row["kind"],"ref":row["ref"],"conversation_id":row["topic"],
                  "requires_reply":bool(row["needs_reply"]),"urgent":bool(row["priority"])}
        if row["kind"] == "decision":
            details = db.execute("""SELECT state FROM board_changes WHERE run_id=? AND id=? AND requester=?
                            UNION ALL SELECT state FROM board_rooms WHERE run_id=? AND id=? AND requester=?""",
                            (row["run_id"],row["ref"],actor)*2).fetchone()
            notice["state"] = details[0] if details else "expired"
        return notice

    def pending_wake(self, db, actor, expected=None, *, urgent_only=False):
        run = self.for_member(db,actor)
        if not run or self.exchanging(db,actor) or db.execute("""SELECT 1 FROM agent_tasks
                WHERE child_id=? AND status IN ('running','overdue','buffered')
                UNION ALL SELECT 1 FROM agent_suspended_nodes WHERE session_id=?""",(actor,actor)).fetchone():
            return None
        now = self.host._clock()
        rows = db.execute("""SELECT * FROM board_wakes WHERE run_id=? AND recipient=? AND taken IS NULL
                            ORDER BY priority DESC,rowid""",(run["id"],actor)).fetchall()
        if not rows:
            return None
        pending = []
        for row in rows:
            if not self.relevant(db,run,actor,row):
                db.execute("DELETE FROM board_wakes WHERE id=?",(row["id"],))
                continue
            pending.append(row)
            if len(pending)>=32:
                break
        if not pending or (urgent_only and not pending[0]["priority"]):
            return None
        if not expected:
            count = db.execute("""SELECT count(DISTINCT taken) FROM board_wakes
                WHERE recipient=? AND taken>?""",(actor,now-60)).fetchone()[0]
            if count >= 10:
                return None
            # Keep the offered identifier stable when urgent messages join the batch.
            return {"task_id":min(pending,key=lambda w:w["created"])["id"],"attempt":1,"stage":1}
        if expected["attempt"] != 1 or expected["stage"] != 1 or not any(w["id"]==expected["task_id"] for w in pending):
            return None
        db.executemany("UPDATE board_wakes SET taken=? WHERE id=?",((now,r["id"]) for r in pending))
        return {"kind":"board_wake", "run_id":run["id"],
                "notifications":[self.describe_wake(db,actor,r) for r in pending]}
