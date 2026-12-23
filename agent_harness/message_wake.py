"""Coalesced native notifications. Payloads stay in the existing mailboxes."""

from uuid import uuid4


class MessageWake:
    @staticmethod
    def init_message_wakes(db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS message_wakes(
                id TEXT PRIMARY KEY, recipient TEXT NOT NULL, seq INTEGER UNIQUE NOT NULL,
                binding TEXT NOT NULL, expires REAL NOT NULL, taken REAL
            );
            CREATE INDEX IF NOT EXISTS message_wakes_inbox ON message_wakes(recipient,taken,seq);
            CREATE INDEX IF NOT EXISTS message_wakes_expiry ON message_wakes(expires);
            CREATE TABLE IF NOT EXISTS message_native_wakes(
                task_id TEXT PRIMARY KEY,attempt INTEGER,stage INTEGER,submission_id TEXT,
                turn_id TEXT,error TEXT,generation INTEGER NOT NULL DEFAULT 0,activated_submission TEXT
            );
            CREATE TRIGGER IF NOT EXISTS message_wake_cleanup AFTER DELETE ON message_wakes
            BEGIN
                DELETE FROM message_native_wakes WHERE task_id=OLD.id;
            END;
        """)

    def _plain(self, db, recipient):
        board = getattr(self, "board", None)
        return not board or not board.for_member(db, recipient)

    def _queue_notice(self, db, recipient, seq, binding):
        if not self._plain(db, recipient):
            return
        now = self._clock()
        db.execute("DELETE FROM message_wakes WHERE expires<=?", (now,))
        db.execute(
            "INSERT INTO message_wakes VALUES(?,?,?,?,?,NULL)",
            (
                "mail-" + uuid4().hex,
                recipient,
                seq,
                binding,
                now + self._unread_payload_ttl,
            ),
        )

    def _new_mail(self, db, recipient, seq, graph_id, sender):
        binding = db.execute(
            """SELECT id FROM agent_bindings WHERE active=1 AND graph_id=?
            AND ((parent_id=? AND child_id=?) OR (parent_id=? AND child_id=?))""",
            (graph_id, sender, recipient, recipient, sender),
        ).fetchone()
        if not binding:
            return
        self._queue_notice(db, recipient, seq, binding[0])

    def _unread_mail(self, db, task):
        if not task["topic_id"] or not self._plain(db, task["child_id"]):
            return False
        return bool(
            db.execute(
                """SELECT 1 FROM agent_graph_messages m
            JOIN agent_bindings b ON b.graph_id=m.graph_id
            JOIN message_wakes w ON w.seq=m.seq
            JOIN agent_bindings route ON route.id=w.binding AND route.active=1
            WHERE b.id=? AND m.recipient_id=? AND m.acknowledged=0 AND m.topic_id<>?
              AND m.expires_at>? LIMIT 1""",
                (task["binding_id"], task["child_id"], task["topic_id"], self._clock()),
            ).fetchone()
        )

    def _message_offer(self, db, recipient, expected=None):
        now = self._clock()
        if not db.execute(
            "SELECT 1 FROM message_wakes WHERE recipient=? AND taken IS NULL AND expires>?",
            (recipient, now),
        ).fetchone() or not self._plain(db, recipient):
            return None
        if db.execute(
            """SELECT 1 FROM agent_tasks WHERE child_id=? AND status IN ('running','overdue','buffered')
                         UNION ALL SELECT 1 FROM agent_suspended_nodes WHERE session_id=?""",
            (recipient, recipient),
        ).fetchone():
            return None
        if (
            db.execute(
                "SELECT count(DISTINCT taken) FROM message_wakes WHERE recipient=? AND taken>?",
                (recipient, now - 60),
            ).fetchone()[0]
            >= 10
        ):
            return None
        rows = db.execute(
            """SELECT w.id,w.seq,e.task_id,e.event FROM message_wakes w
            JOIN agent_session_events e ON e.seq=w.seq
            JOIN agent_bindings b ON b.id=w.binding AND b.active=1
            JOIN agent_payloads p ON p.seq=w.seq AND e.session_id=w.recipient
            LEFT JOIN agent_event_acks a ON a.seq=w.seq
            LEFT JOIN agent_graph_messages m ON m.seq=w.seq
            WHERE w.recipient=? AND w.taken IS NULL AND w.expires>? AND a.seq IS NULL
              AND w.seq>? AND (e.event='graph_message' OR w.seq>?) AND (e.event!='graph_message' OR (m.acknowledged=0 AND m.expires_at>?))
            ORDER BY w.seq LIMIT 32""",
            (
                recipient,
                now,
                self._inbox_baseline,
                self._inbox_acks.get(recipient, 0),
                now,
            ),
        ).fetchall()
        if not rows:
            return None
        key = {"task_id": rows[0]["id"], "attempt": 1, "stage": 1}
        if not expected:
            return key
        if expected != key:
            return None
        db.executemany(
            "UPDATE message_wakes SET taken=? WHERE id=?",
            ((now, r["id"]) for r in rows),
        )
        return {
            **key,
            "kind": "message_wake",
            "notifications": [
                {"event": r["event"], "task_id": r["task_id"], "seq": r["seq"]}
                for r in rows
            ],
        }
