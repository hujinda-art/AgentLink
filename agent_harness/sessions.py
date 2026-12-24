"""Task exchange for independently running agent sessions in one host."""

import json
import os
import secrets
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from math import isfinite
from threading import Lock
from time import time
from uuid import uuid4

from .session_deadlines import SessionDeadlines
from . import adapter_schema
from .message_wake import MessageWake
from .session_recovery import SessionRecovery
from agent_sessions.collaboration_skill import claim_skill, load_session_skill
from .session_graph import SessionGraph
from .strict_board import StrictBoard
from . import workspace as resources
from .session_protocol import (ACTIVE_STATUSES, DispatchRequestConflict, PanelMember, PanelTreeRoot, SessionConflict, TopologyChanged,
                               _digest, _text)
from .collaboration import Collaboration
from .session_topology import group_routes, topology_of, tree_links, validate_links


PROFILE_LIST_FIELDS = ("capabilities", "traits", "deliverables", "limitations")
RESULT_EVENTS = ("completed", "failed", "declined", "needs_clarification", "clarification_limit")
MAX_TASK_MESSAGES = 64
MAX_TASK_MESSAGE_BYTES = 128 * 1024
DURABLE_REPORTS = (*RESULT_EVENTS, "overall_timeout")
TASK_REPORT_EVENTS = (*DURABLE_REPORTS, "extension_requested", "extension_denied")
FOLLOWUP_EVENTS = {*RESULT_EVENTS, "queue_timeout", "timeout", "delivery_timeout",
                   "clarification_timeout", "overall_timeout", "cancelled", "interrupted",
                   "extension_requested", "extension_denied", "extension_timeout"}
TERMINAL_EVENTS = FOLLOWUP_EVENTS - {"needs_clarification", "extension_requested"}
PHASE_TIMEOUTS = {
    "queued": "queue_timeout", "resumable": "queue_timeout", "running": "timeout",
    "buffered": "delivery_timeout", "needs_clarification": "clarification_timeout",
    "extension_requested": "extension_timeout",
}
SUBTASK_TABLE = """
    CREATE TABLE IF NOT EXISTS agent_subtasks (
        task_id TEXT PRIMARY KEY REFERENCES agent_tasks(id),
        upstream_id TEXT NOT NULL REFERENCES agent_tasks(id),
        upstream_attempt INTEGER NOT NULL,
        upstream_stage INTEGER NOT NULL
    )
"""


@dataclass
class EventPayload:
    body: dict
    session: str
    task: str | None
    event: str
    created_at: float
    consumed_at: float | None = None
    entry_id: str | None = None


StageKey = tuple[str, int, int]
Reply = tuple[str, str]


@dataclass
class PendingWrites:
    # Publish cache changes only after the durable transaction commits.
    enqueue: dict[StageKey, tuple[str, Reply]] = field(default_factory=dict)
    discard: dict[StageKey, str] = field(default_factory=dict)
    released: set[str] = field(default_factory=set)
    previous_cursors: dict[str, int | None] = field(default_factory=dict)
    events: dict[int, EventPayload] = field(default_factory=dict)


class SessionExchange(MessageWake, Collaboration, SessionRecovery, SessionDeadlines):
    """SQLite owns task state, envelopes and delivery acknowledgements."""

    def __init__(self, connect, *, stage_timeout, queue_timeout=300, inbox_capacity=8, clock=time,
                 consumed_payload_ttl=60, unread_payload_ttl=900, batch_result_ttl=900,
                 presence_ttl=30, task_timeout=600, max_task_timeout=1800, hard_grace=120):
        if type(inbox_capacity) is not int or inbox_capacity < 1:
            raise ValueError("收件箱容量必须是正整数")
        if any(not isfinite(ttl) or ttl <= 0 for ttl in
               (consumed_payload_ttl, unread_payload_ttl, batch_result_ttl, presence_ttl, task_timeout)):
            raise ValueError("回包保留时间、任务总时限和在线租约必须是有限的正数")
        self._connect = connect
        self._clock = clock
        self._stage_timeout = stage_timeout
        self._queue_timeout = queue_timeout
        self._task_timeout = task_timeout
        if not isfinite(max_task_timeout) or max_task_timeout < task_timeout:
            raise ValueError("任务总时限上限必须不小于默认总时限")
        self._max_task_timeout = max_task_timeout
        if not isfinite(hard_grace) or hard_grace <= 0:
            raise ValueError("执行宽限期必须为有限正数")
        self._hard_grace = hard_grace
        self._lock = Lock()
        self._listeners = {}
        self._content = {}
        self._result_outbox: dict[str, OrderedDict[StageKey, Reply]] = {}
        self._inbox_capacity = inbox_capacity
        self._inbox_acks = {}
        self._consumed_payload_ttl = consumed_payload_ttl
        self._unread_payload_ttl = unread_payload_ttl
        self._batch_result_ttl = batch_result_ttl
        self._presence_ttl = presence_ttl
        self._next_prune = self._clock()
        self._leases = {}
        self.graph = SessionGraph(self)
        self.board = StrictBoard(self)
        with connect() as db:
            self.init_message_wakes(db)
            db.executescript(adapter_schema.TABLE)
            db.executescript("""
                CREATE TABLE IF NOT EXISTS agent_sessions (
                    id TEXT PRIMARY KEY, label TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS agent_session_runtime (
                    session_id TEXT PRIMARY KEY REFERENCES agent_sessions(id),
                    backend TEXT NOT NULL, model_name TEXT, discoverable INTEGER NOT NULL,
                    workspace TEXT, native_session_id TEXT, native_title TEXT, native_preview TEXT
                );
                CREATE TABLE IF NOT EXISTS agent_session_profiles (
                    session_id TEXT PRIMARY KEY REFERENCES agent_sessions(id),
                    body TEXT NOT NULL, published_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS agent_session_capabilities (
                    session_id TEXT PRIMARY KEY REFERENCES agent_sessions(id),
                    knowledge_bases TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS agent_session_workers (
                    session_id TEXT PRIMARY KEY REFERENCES agent_sessions(id)
                );
                CREATE TABLE IF NOT EXISTS agent_bindings (
                    id TEXT PRIMARY KEY,
                    parent_id TEXT NOT NULL REFERENCES agent_sessions(id),
                    child_id TEXT NOT NULL REFERENCES agent_sessions(id),
                    active INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS agent_session_trees (
                    root_id TEXT PRIMARY KEY REFERENCES agent_sessions(id),
                    template TEXT NOT NULL,
                    revision INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS agent_session_tree_members (
                    session_id TEXT PRIMARY KEY REFERENCES agent_sessions(id),
                    root_id TEXT NOT NULL REFERENCES agent_session_trees(root_id),
                    position INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS agent_tree_roster ON agent_session_tree_members(root_id, position);
                CREATE TABLE IF NOT EXISTS panel_node_roles (
                    session_id TEXT PRIMARY KEY REFERENCES agent_sessions(id) ON DELETE CASCADE,
                    role TEXT NOT NULL, prompt TEXT NOT NULL, version INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS panel_node_names (
                    harness TEXT NOT NULL, native_id TEXT NOT NULL, label TEXT NOT NULL,
                    PRIMARY KEY(harness, native_id)
                );
                CREATE TABLE IF NOT EXISTS codex_tree_sessions (
                    thread_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL UNIQUE REFERENCES agent_sessions(id),
                    token TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS codex_tree_groups (
                    root_id TEXT PRIMARY KEY REFERENCES agent_session_trees(root_id),
                    enabled INTEGER NOT NULL DEFAULT 1,
                    desktop_root INTEGER NOT NULL DEFAULT 0,
                    desktop_children INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS agent_tasks (
                    id TEXT PRIMARY KEY, binding_id TEXT NOT NULL REFERENCES agent_bindings(id),
                    parent_id TEXT NOT NULL REFERENCES agent_sessions(id),
                    child_id TEXT NOT NULL REFERENCES agent_sessions(id),
                    status TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
                    expires_at REAL, created_at REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS agent_running_task
                    ON agent_tasks(child_id) WHERE status = 'running';
                CREATE INDEX IF NOT EXISTS agent_child_queue ON agent_tasks(child_id, status, created_at);
                CREATE INDEX IF NOT EXISTS agent_query_history ON agent_tasks(parent_id, created_at);
                CREATE INDEX IF NOT EXISTS agent_task_deadlines ON agent_tasks(status, expires_at);
                CREATE TABLE IF NOT EXISTS agent_session_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES agent_sessions(id),
                    event TEXT NOT NULL, task_id TEXT REFERENCES agent_tasks(id), created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS codex_tree_wakes (
                    task_id TEXT NOT NULL REFERENCES agent_tasks(id),
                    attempt INTEGER NOT NULL,
                    stage INTEGER NOT NULL,
                    submission_id TEXT,
                    turn_id TEXT,
                    error TEXT,
                    PRIMARY KEY(task_id, attempt, stage)
                );
                CREATE INDEX IF NOT EXISTS agent_event_inbox ON agent_session_events(session_id, seq);
                CREATE TABLE IF NOT EXISTS agent_event_acks (
                    seq INTEGER PRIMARY KEY REFERENCES agent_session_events(seq)
                );
                CREATE TABLE IF NOT EXISTS agent_task_batches (
                    id TEXT PRIMARY KEY,
                    parent_id TEXT NOT NULL REFERENCES agent_sessions(id),
                    finished_at REAL
                );
                CREATE TABLE IF NOT EXISTS agent_batch_items (
                    task_id TEXT PRIMARY KEY REFERENCES agent_tasks(id),
                    batch_id TEXT NOT NULL REFERENCES agent_task_batches(id),
                    position INTEGER NOT NULL,
                    UNIQUE(batch_id, position)
                );
                CREATE TABLE IF NOT EXISTS agent_dispatch_requests (
                    parent_id TEXT NOT NULL REFERENCES agent_sessions(id),
                    request_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    response TEXT NOT NULL,
                    PRIMARY KEY(parent_id, request_id)
                );
                CREATE TABLE IF NOT EXISTS agent_graph_messages (
                    seq INTEGER PRIMARY KEY REFERENCES agent_session_events(seq),
                    graph_id TEXT NOT NULL, message_id TEXT NOT NULL, topic_id TEXT NOT NULL,
                    sender_id TEXT NOT NULL REFERENCES agent_sessions(id),
                    recipient_id TEXT NOT NULL REFERENCES agent_sessions(id),
                    acknowledged INTEGER NOT NULL DEFAULT 0, expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS graph_mailbox
                    ON agent_graph_messages(graph_id, recipient_id, acknowledged, seq);
                CREATE INDEX IF NOT EXISTS graph_topic_mail
                    ON agent_graph_messages(graph_id, topic_id, recipient_id, seq);
                CREATE INDEX IF NOT EXISTS task_events_by_participant ON agent_session_events(task_id,session_id,seq);
            """)
            db.execute("BEGIN IMMEDIATE")
            # A graph route is directed for task delivery only. Tree routes retain the single-parent invariant.
            if "graph_id" not in {row["name"] for row in db.execute("PRAGMA table_info(agent_bindings)")}:
                db.execute("ALTER TABLE agent_bindings ADD COLUMN graph_id TEXT")
                db.execute("DROP INDEX IF EXISTS agent_active_parent")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS agent_active_parent
                          ON agent_bindings(child_id) WHERE active=1 AND graph_id IS NULL""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS agent_active_route
                          ON agent_bindings(parent_id,child_id) WHERE active=1""")
            if "graph_id" not in {row["name"] for row in db.execute("PRAGMA table_info(agent_session_trees)")}:
                db.execute("ALTER TABLE agent_session_trees ADD COLUMN graph_id TEXT")
                db.execute("ALTER TABLE agent_session_trees ADD COLUMN manager_id TEXT REFERENCES agent_sessions(id)")
            runtime_columns = {column["name"] for column in db.execute("PRAGMA table_info(agent_session_runtime)")}
            for column in ("workspace", "native_session_id", "native_title", "native_preview"):
                if column not in runtime_columns:
                    db.execute(f"ALTER TABLE agent_session_runtime ADD COLUMN {column} TEXT")
            group_columns = {column["name"] for column in db.execute("PRAGMA table_info(codex_tree_groups)")}
            for column in ("desktop_root", "desktop_children"):
                if column not in group_columns:
                    db.execute(f"ALTER TABLE codex_tree_groups ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
            # Upgrade existing groups once. Preserve subsequent explicit API pauses on restart.
            db.execute("CREATE TABLE IF NOT EXISTS panel_migrations (name TEXT PRIMARY KEY)")
            if db.execute("INSERT OR IGNORE INTO panel_migrations VALUES ('auto_claim_by_default')").rowcount:
                db.execute("UPDATE codex_tree_groups SET enabled=1 WHERE enabled=0")
            self._upgrade_subtask_table(db)
            if "generation" not in {row["name"] for row in db.execute("PRAGMA table_info(codex_tree_wakes)")}:
                db.execute("ALTER TABLE codex_tree_wakes ADD COLUMN generation INTEGER NOT NULL DEFAULT 0")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(agent_tasks)")}
            if "stage" not in columns:
                db.execute("ALTER TABLE agent_tasks ADD COLUMN stage INTEGER NOT NULL DEFAULT 1")
            if "wait_reason" not in columns:
                db.execute("ALTER TABLE agent_tasks ADD COLUMN wait_reason TEXT")
            if "stage_timeout_seconds" not in columns:
                db.execute("ALTER TABLE agent_tasks ADD COLUMN stage_timeout_seconds INTEGER")
            if "updates_after" not in columns:
                db.execute("ALTER TABLE agent_tasks ADD COLUMN updates_after INTEGER")
            if "topic_id" not in columns:
                db.execute("ALTER TABLE agent_tasks ADD COLUMN topic_id TEXT")
            if "background" not in columns:
                db.execute("ALTER TABLE agent_tasks ADD COLUMN background INTEGER NOT NULL DEFAULT 0")
                db.execute("UPDATE agent_tasks SET background=1 WHERE topic_id IS NOT NULL")
            if "result_digest" not in columns:
                db.execute("ALTER TABLE agent_tasks ADD COLUMN result_digest TEXT")
            if "workspace_access" not in columns:
                db.execute("ALTER TABLE agent_tasks ADD COLUMN workspace_access TEXT NOT NULL DEFAULT 'write'")
            if "claimed_workspace" not in columns:
                db.execute("ALTER TABLE agent_tasks ADD COLUMN claimed_workspace TEXT")
            if "file_plan" not in columns:
                db.execute("ALTER TABLE agent_tasks ADD COLUMN file_plan TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS workspace_holders ON agent_tasks(status,claimed_workspace) "
                       "WHERE status IN ('running','overdue') AND claimed_workspace IS NOT NULL")
            db.execute("CREATE INDEX IF NOT EXISTS graph_task_topic ON agent_tasks(topic_id,child_id)")
            self._upgrade_deadlines(db)
            if "grace_seconds" not in columns:
                db.execute("ALTER TABLE agent_tasks ADD COLUMN grace_seconds REAL")
                db.execute("UPDATE agent_tasks SET grace_seconds=?", (self._hard_grace,))
            if "alert_seq" not in columns:
                db.execute("ALTER TABLE agent_tasks ADD COLUMN alert_seq INTEGER")
            if "paused_seconds" not in columns:
                db.execute("ALTER TABLE agent_tasks ADD COLUMN paused_seconds REAL NOT NULL DEFAULT 0")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS agent_executing ON agent_tasks(child_id) "
                       "WHERE status IN ('running','overdue')")
            if "delivery_policy" not in {r[1] for r in db.execute("PRAGMA table_info(agent_tasks)")}:
                db.execute("ALTER TABLE agent_tasks ADD COLUMN delivery_policy TEXT NOT NULL DEFAULT 'inherit_on_takeover'")
            self.board.init(db)
            for table in ("codex_tree_wakes", "board_native_wakes"):
                if "activated_submission" not in {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN activated_submission TEXT")
            self._load_recovery(db, EventPayload)

    def _upgrade_deadlines(self, db):
        if not any(column["name"] == "overall_deadline_at" for column in db.execute("PRAGMA table_info(agent_tasks)")):
            db.execute("ALTER TABLE agent_tasks ADD COLUMN overall_deadline_at REAL")
            db.execute(
                """WITH RECURSIVE deadlines(id, deadline) AS (
                       SELECT t.id, t.created_at + ? FROM agent_tasks t
                       WHERE NOT EXISTS (SELECT 1 FROM agent_subtasks s WHERE s.task_id=t.id)
                       UNION ALL
                       SELECT s.task_id, d.deadline FROM agent_subtasks s JOIN deadlines d ON d.id=s.upstream_id
                   )
                   UPDATE agent_tasks SET overall_deadline_at=(
                       SELECT deadline FROM deadlines WHERE deadlines.id=agent_tasks.id
                   )""", (self._task_timeout,),
            )
        if not any(column["name"] == "finished_at" for column in db.execute("PRAGMA table_info(agent_task_batches)")):
            db.execute("ALTER TABLE agent_task_batches ADD COLUMN finished_at REAL")
            db.execute(
                f"""UPDATE agent_task_batches AS batch SET finished_at=(
                        SELECT max(e.created_at) FROM agent_batch_items b JOIN agent_session_events e ON e.task_id=b.task_id
                        WHERE b.batch_id=batch.id
                    ) WHERE NOT EXISTS (
                        SELECT 1 FROM agent_batch_items b JOIN agent_tasks t ON t.id=b.task_id
                        WHERE b.batch_id=batch.id AND t.status IN {ACTIVE_STATUSES}
                    )""",
            )
        db.execute(f"CREATE INDEX IF NOT EXISTS agent_overall_deadline ON agent_tasks(overall_deadline_at) "
                   f"WHERE status IN {ACTIVE_STATUSES}")

    @staticmethod
    def _upgrade_subtask_table(db):
        if any(index["origin"] == "u" for index in db.execute("PRAGMA index_list(agent_subtasks)")):
            db.execute("ALTER TABLE agent_subtasks RENAME TO agent_subtasks_previous")
            db.execute(SUBTASK_TABLE)
            db.execute("""INSERT INTO agent_subtasks
                          SELECT task_id,upstream_id,upstream_attempt,upstream_stage FROM agent_subtasks_previous""")
            db.execute("DROP TABLE agent_subtasks_previous")
        else:
            db.execute(SUBTASK_TABLE)
        db.execute("CREATE INDEX IF NOT EXISTS agent_subtask_parent "
                   "ON agent_subtasks(upstream_id, upstream_attempt, upstream_stage)")

    @contextmanager
    def _transaction(self):
        with self._lock, self._locked_transaction() as transaction:
            yield transaction

    @contextmanager
    def _locked_transaction(self):
        staged = PendingWrites()
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                yield db, staged
                self._flush_result_outbox(db, staged)
                self._persist_delivery(db, staged)
        except BaseException:
            for receiver, previous in staged.previous_cursors.items():
                if previous is None:
                    self._inbox_acks.pop(receiver, None)
                else:
                    self._inbox_acks[receiver] = previous
            raise
        self._content.update(staged.events)
        for key, receiver in staged.discard.items():
            queue = self._result_outbox.get(receiver)
            if queue:
                queue.pop(key, None)
                if not queue:
                    del self._result_outbox[receiver]
        for key, (receiver, reply) in staged.enqueue.items():
            if key not in staged.discard:
                self._result_outbox.setdefault(receiver, OrderedDict())[key] = reply

    def _record_event(self, db, session, event, task_id=None):
        now = self._clock()
        seq = db.execute(
            "INSERT INTO agent_session_events(session_id,event,task_id,created_at) VALUES (?,?,?,?)",
            (session, event, task_id, now),
        ).lastrowid
        return seq, now

    def _notify(self, db, staged, session, event, task_id=None, content=None, *, entry_id=None):
        seq, created_at = self._record_event(db, session, event, task_id)
        if content is not None:
            if event == "graph_message":
                entry_id = self.board.seal_mail(db, session, content)
            elif task_id and event in ("task_message", "update_checkpoint"):
                entry_id = self.board.seal_task(db, task_id, event, content)
            if entry_id:
                db.execute("INSERT INTO board_delivery VALUES (?,?)", (seq, entry_id))
            staged.events[seq] = EventPayload(content, session, task_id, event, created_at, entry_id=entry_id)
        return seq

    def _payload(self, seq):
        payload = self._content.get(seq)
        return payload.body if payload else None

    def prune_payloads(self):
        now = self._clock()
        if now < self._next_prune:
            return
        expired = []
        with self._lock:
            if now < self._next_prune:
                return
            for session in list(self._leases):
                self._presence(None, session, known=True)
            self._next_prune = now + min(5, self._consumed_payload_ttl, self._unread_payload_ttl,
                                         self._batch_result_ttl, self._task_timeout)
            with self._locked_transaction() as (db, staged):
                self._expire(db, staged)
                protected = self._payload_dependencies(db, now) if self._content else set()
                unread_graph = {row[0] for row in db.execute(
                    f"""SELECT m.seq FROM agent_graph_messages m WHERE m.expires_at>? AND m.seq>?
                        AND (m.acknowledged=0 OR EXISTS (
                          SELECT 1 FROM agent_tasks t WHERE t.topic_id=m.topic_id AND t.status IN {ACTIVE_STATUSES}
                          AND (t.child_id=m.recipient_id OR t.parent_id=m.recipient_id)))""",
                    (now, self._inbox_baseline),
                )}
                consumed = []
                for seq, payload in self._content.items():
                    if seq in unread_graph:
                        continue
                    if payload.event == "graph_message":
                        expired.append(seq)
                        continue
                    if payload.consumed_at is None and (
                        seq <= self._inbox_acks.get(payload.session, 0)
                        or (payload.event in DURABLE_REPORTS and db.execute(
                            "SELECT 1 FROM agent_event_acks WHERE seq=?", (seq,),
                        ).fetchone() is not None)
                    ):
                        consumed.append(seq)
                    if (payload.task, payload.event) in protected:
                        continue
                    if payload.consumed_at is None and payload.event in DURABLE_REPORTS and db.execute(
                        "SELECT 1 FROM agent_tasks WHERE id=? AND parent_id=?", (payload.task, payload.session)
                    ).fetchone():
                        continue  # A result never expires merely because the reader is offline.
                    if payload.consumed_at is not None:
                        deadline = payload.consumed_at + self._consumed_payload_ttl
                    else:
                        deadline = payload.created_at + self._unread_payload_ttl
                    if now >= deadline:
                        expired.append(seq)
                db.executemany("UPDATE agent_payloads SET consumed_at=? WHERE seq=?", ((now, seq) for seq in consumed))
                db.executemany("DELETE FROM agent_payloads WHERE seq=?", ((seq,) for seq in expired))
            for seq in consumed:
                self._content[seq].consumed_at = now
            for seq in expired:
                del self._content[seq]

    def _payload_dependencies(self, db, now):
        protected = {
            (row["id"], event)
            for row in db.execute(f"SELECT id FROM agent_tasks WHERE status IN {ACTIVE_STATUSES}")
            for event in ("dispatched", "clarified", "needs_clarification", "extension_requested", "requeued",
                          "extension_approved", "task_message", "update_checkpoint")
        }
        protected.update(
            (row["task_id"], event) for row in db.execute(
                f"""SELECT s.task_id FROM agent_subtasks s JOIN agent_tasks p ON p.id=s.upstream_id
                    WHERE p.attempt=s.upstream_attempt AND p.status IN {ACTIVE_STATUSES}"""
            ) for event in (*TASK_REPORT_EVENTS, "task_message")
        )
        protected.update(
            (row["task_id"], event) for row in db.execute(
                """SELECT i.task_id FROM agent_task_batches b JOIN agent_batch_items i ON i.batch_id=b.id
                   WHERE b.finished_at IS NULL OR b.finished_at > ?""", (now - self._batch_result_ttl,),
            ) for event in TASK_REPORT_EVENTS
        )
        return protected

    def _task_event(self, db, staged, task, kind, content=None):
        entry_id = self.board.seal_task(db, task["id"], kind, content) if content is not None else None
        for recipient in (task["parent_id"], task["child_id"]):
            seq = self._notify(db, staged, recipient, kind, task["id"], content, entry_id=entry_id)
            if recipient == task["parent_id"] and (kind in FOLLOWUP_EVENTS or kind == "suspended"):
                if kind in TASK_REPORT_EVENTS and not db.execute(
                        "SELECT 1 FROM agent_subtasks WHERE task_id=?", (task["id"],)).fetchone():
                    run = self.board.for_member(db,recipient)
                    original = self.board.task_run(db,task["id"])
                    if run and original and original[0] == run["id"]:
                        urgent = kind in ("extension_requested","needs_clarification")
                        self.board.schedule(db,run,task["child_id"],recipient,
                            "extension" if kind=="extension_requested" else "result",task["id"],
                            "urgent" if urgent else "request")
                    elif not run:
                        self._queue_notice(db, recipient, seq, task["binding_id"])
                # A synchronous join consumes its own replies without a separate inbox reader.
                # _payload_dependencies keeps the actual data until the coordinator is finished.
                if kind in RESULT_EVENTS and self._collecting_result(db, task):
                    db.execute("INSERT OR IGNORE INTO agent_event_acks VALUES (?)", (seq,))
                self._wake_for_update(db, recipient, task["id"], seq)
        if kind in FOLLOWUP_EVENTS:
            db.execute(
                """UPDATE agent_tasks AS parent_task SET status='resumable', expires_at=?
                   WHERE parent_task.status='waiting_subtask' AND parent_task.updates_after IS NULL
                     AND (parent_task.id, parent_task.attempt) = (
                       SELECT upstream_id, upstream_attempt FROM agent_subtasks WHERE task_id=?
                   ) AND NOT EXISTS (
                       SELECT 1 FROM agent_subtasks s JOIN agent_tasks child ON child.id=s.task_id
                       WHERE s.upstream_id=parent_task.id AND s.upstream_attempt=parent_task.attempt
                         AND child.background=0
                         AND child.status IN ('queued','resumable','running','overdue','waiting_subtask','buffered','suspended','taken_over')
                   )""", (self._clock() + self._queue_timeout, task["id"]),
            )
        if kind in TERMINAL_EVENTS:
            db.execute("DELETE FROM agent_pauses WHERE task_id=?", (task["id"],))
        if kind in TERMINAL_EVENTS or kind == "needs_clarification":
            if task["parent_id"] in self._result_outbox or staged.enqueue:
                staged.discard[(task["id"], task["attempt"], task["stage"])] = task["parent_id"]
            self._close_dependencies(db, staged, task)
        if kind in TERMINAL_EVENTS:
            db.execute(
                f"""UPDATE agent_task_batches AS batch SET finished_at=?
                    WHERE id=(SELECT batch_id FROM agent_batch_items WHERE task_id=?)
                      AND finished_at IS NULL AND NOT EXISTS (
                          SELECT 1 FROM agent_batch_items i JOIN agent_tasks t ON t.id=i.task_id
                          WHERE i.batch_id=batch.id AND t.status IN {ACTIVE_STATUSES}
                      )""", (self._clock(), task["id"]),
            )

    def _close_dependencies(self, db, staged, task):
        # No later model stage will consume these dependent replies. Free only
        # the slots belonging to this attempt, leaving unrelated work untouched.
        released = db.execute(
            """INSERT OR IGNORE INTO agent_event_acks
               SELECT e.seq FROM agent_subtasks s JOIN agent_session_events e ON e.task_id=s.task_id
               WHERE s.upstream_id=? AND s.upstream_attempt=? AND e.session_id=?
               AND e.event IN ('completed','failed','declined','needs_clarification','clarification_limit')""",
            (task["id"], task["attempt"], task["child_id"]),
        )
        if released.rowcount:
            staged.released.add(task["child_id"])
        children = db.execute(
            f"""SELECT t.* FROM agent_subtasks s JOIN agent_tasks t ON t.id=s.task_id
                WHERE s.upstream_id=? AND s.upstream_attempt=? AND t.status IN {ACTIVE_STATUSES}""",
            (task["id"], task["attempt"]),
        ).fetchall()
        for child in children:
            db.execute("UPDATE agent_tasks SET status='cancelled',expires_at=NULL WHERE id=?", (child["id"],))
            self._task_event(db, staged, child, "cancelled")

    def _expire(self, db, staged, now=None):
        if now is None:
            now = self._clock()
        self.board.match_help(db, now)
        self.board.release_exchanges(db, now)
        for active in db.execute("SELECT actor FROM board_exchange WHERE expires>?",(now,)).fetchall():
            self.board.defer_queue(db, active[0], now)
        self._check_workers(db, staged)
        rows = db.execute(
            f"""SELECT * FROM agent_tasks WHERE status IN {ACTIVE_STATUSES}
                AND status NOT IN ('suspended','taken_over')
                AND NOT EXISTS (SELECT 1 FROM agent_reply_fifo f WHERE f.task_id=agent_tasks.id)
                AND (overall_deadline_at <= ? OR expires_at <= ?) ORDER BY created_at, rowid""", (now, now),
        ).fetchall()
        expired = []
        for task in reversed(rows):
            if (now >= task["overall_deadline_at"] + task["grace_seconds"]
                    and task["status"] in ("running", "overdue", "waiting_subtask", "resumable") and db.execute(
                """WITH RECURSIVE branch(id, attempt, status) AS (
                       SELECT id,attempt,status FROM agent_tasks WHERE id=?
                       UNION ALL
                       SELECT t.id,t.attempt,t.status FROM branch b JOIN agent_subtasks s
                         ON s.upstream_id=b.id AND s.upstream_attempt=b.attempt
                         JOIN agent_tasks t ON t.id=s.task_id
                   ) SELECT 1 FROM branch WHERE status IN ('suspended','taken_over') LIMIT 1""",
                (task["id"],),
            ).fetchone()):
                self._pause(db, staged, task, "downstream_paused", blocked=True)
                continue
            if self._execution_deadline(db, staged, task, now, expired):
                continue
            phase_deadline = task["expires_at"]
            total_won = phase_deadline is None or task["overall_deadline_at"] <= phase_deadline
            expired.append((task, "overall_timeout" if total_won else PHASE_TIMEOUTS[task["status"]]))
        expired.reverse()
        # End all expired descendants before emitting events that might wake an upstream stage.
        db.executemany("UPDATE agent_tasks SET status=?, expires_at=NULL WHERE id=?",
                       [(status, task["id"]) for task, status in expired])
        for task, status in expired:
            evidence = self._timeout_evidence(db, staged, task) if status == "overall_timeout" else None
            self._task_event(db, staged, task, status, evidence)

        self.board.resume_waiters(db,now)

    def interrupt_unfinished(self):
        with self._transaction() as (db, staged):
            rows = db.execute(
                f"SELECT * FROM agent_tasks WHERE status IN {ACTIVE_STATUSES}"
            ).fetchall()
            db.executemany("UPDATE agent_tasks SET status='interrupted', expires_at=NULL WHERE id=?",
                           [(task["id"],) for task in rows])
            for task in rows:
                self._task_event(db, staged, task, "interrupted")

    @staticmethod
    def _session(db, token):
        if isinstance(token, (PanelTreeRoot, PanelMember)) and not token.operator:
            if StrictBoard.for_member(db, token.session_id):
                raise PermissionError("请先解锁 Strict 协作黑板")
        if isinstance(token, PanelTreeRoot):
            if not db.execute(
                """SELECT 1 FROM codex_tree_groups g JOIN agent_session_trees t ON t.root_id=g.root_id
                   WHERE t.root_id=? AND t.graph_id IS NULL""", (token.session_id,)
            ).fetchone():
                raise PermissionError("面板主会话与当前树不匹配")
            return token.session_id
        if isinstance(token, PanelMember):
            group = SessionExchange._session_tree(db, token.session_id)
            if not token.graph_id or not group or token.graph_id != group["graph_id"] or not db.execute(
                "SELECT 1 FROM codex_tree_groups WHERE root_id=?", (group["root_id"],)
            ).fetchone():
                raise PermissionError("面板会话与当前图不匹配")
            return token.session_id
        if not isinstance(token, str) or not token or len(token) > 256:
            raise PermissionError("需要有效的会话凭据")
        row = db.execute("SELECT id FROM agent_sessions WHERE token_hash=?", (_digest(token),)).fetchone()
        if row is None:
            raise PermissionError("会话凭据无效")
        return row["id"]

    def register(self, label):
        label = _text(label, "label", limit=100)
        session_id, token = uuid4().hex, secrets.token_urlsafe(32)
        with self._transaction() as (db, _):
            db.execute("INSERT INTO agent_sessions VALUES (?,?,?)", (session_id, label, _digest(token)))
        return {"session_id": session_id, "token": token, "label": label}

    def authenticate(self, token):
        with self._connect() as db:
            return self._session(db, token)

    def configure_runtime(self, token, backend, model_name, discoverable, knowledge_bases=None, *, conversation=None):
        backend = _text(backend, "backend", limit=80)
        if model_name is not None:
            model_name = _text(model_name, "model_name", required=False, limit=200) or None
        if discoverable is not None and type(discoverable) is not bool:
            raise ValueError("discoverable 必须是布尔值")
        if conversation is not None:
            if not isinstance(conversation, dict) or conversation.keys() - {"workspace", "session_id", "title", "preview"}:
                raise ValueError("原会话信息只接受 workspace、session_id、title 和 preview")
            workspace = _text(conversation.get("workspace", ""), "workspace", required=False, limit=1024) or None
            native_session = _text(conversation.get("session_id", ""), "session_id", required=False, limit=160) or None
            title = _text(conversation.get("title", ""), "title", required=False, limit=160) or None
            preview = _text(conversation.get("preview", ""), "preview", required=False, limit=160) or None
            if not native_session and (title or preview):
                raise ValueError("标题或摘要必须对应一个原会话 ID")
        if knowledge_bases is None:
            knowledge_bases = []
        if not isinstance(knowledge_bases, list) or len(knowledge_bases) > 8:
            raise ValueError("knowledge_bases 必须是最多含 8 项的列表")
        mounted = []
        for item in knowledge_bases:
            if not isinstance(item, dict) or item.keys() != {"name", "scope"}:
                raise ValueError("知识库登记只接受 name 和 scope")
            mounted.append({"name": _text(item["name"], "name", limit=160),
                            "scope": _text(item["scope"], "scope", limit=300)})
        with self._transaction() as (db, _):
            session = self._session(db, token)
            self._require_legacy(db, session)
            if discoverable is None:
                previous = db.execute(
                    "SELECT discoverable FROM agent_session_runtime WHERE session_id=?", (session,),
                ).fetchone()
                discoverable = bool(previous["discoverable"]) if previous is not None else True
            db.execute(
                """INSERT INTO agent_session_runtime(session_id,backend,model_name,discoverable) VALUES (?,?,?,?)
                   ON CONFLICT(session_id) DO UPDATE SET backend=excluded.backend,
                   model_name=excluded.model_name, discoverable=excluded.discoverable""",
                (session, backend, model_name, discoverable),
            )
            if conversation is not None:
                db.execute(
                    """UPDATE agent_session_runtime SET workspace=?,native_session_id=?,
                       native_title=CASE WHEN ? OR native_session_id IS NOT ? THEN ? ELSE native_title END,
                       native_preview=CASE WHEN ? OR native_session_id IS NOT ? THEN ? ELSE native_preview END
                       WHERE session_id=?""",
                    (workspace, native_session, "title" in conversation, native_session, title,
                     "preview" in conversation, native_session, preview, session),
                )
            db.execute(
                """INSERT INTO agent_session_capabilities VALUES (?,?)
                   ON CONFLICT(session_id) DO UPDATE SET knowledge_bases=excluded.knowledge_bases""",
                (session, json.dumps(mounted, ensure_ascii=False)),
            )
        return {"session_id": session, "discoverable": discoverable}

    def worker_presence(self, token, lease, active):
        lease = _text(lease, "lease", limit=64)
        if type(active) is not bool:
            raise ValueError("active 必须是布尔值")
        with self._transaction() as (db, staged):
            session = self._session(db, token)
            self._require_legacy(db, session)
            return self._set_presence(db, staged, session, lease, active)

    @staticmethod
    def _require_legacy(db, session):
        if db.execute("SELECT 1 FROM adapter_connections WHERE session_id=?", (session,)).fetchone():
            raise SessionConflict("该会话由 ALAP 管理，请通过适配器协议更新")

    def _set_presence(self, db, staged, session, lease, active):
        if active:
            db.execute("INSERT OR IGNORE INTO agent_session_workers VALUES (?)", (session,))
            self._leases.setdefault(session, {})[lease] = self._clock() + self._presence_ttl
        else:
            leases = self._leases.get(session, {})
            leases.pop(lease, None)
            if not leases:
                self._leases.pop(session, None)
        if active and db.execute("SELECT 1 FROM agent_suspended_nodes WHERE session_id=? AND automatic=1",
                                 (session,)).fetchone():
            self._resume_node(db, staged, session)
        if active and self._presence(db,session)["status"] == "online":
            for row in db.execute("""SELECT t.* FROM agent_tasks t JOIN agent_pauses p ON p.task_id=t.id
                    WHERE t.child_id=? AND t.status='suspended' AND p.reason='waiting_available'""",
                    (session,)).fetchall():
                self._resume(db,staged,row)
        if not active:
            self._check_workers(db, staged)
        return {"presence": self._presence(db, session)}

    def _presence(self, db, session, known=None):
        result = self._worker_status(db, session, known)
        if db is not None and (probe := self._probe_view(db, session)):
            result["quota_probe"] = probe
        return result

    def _worker_status(self, db, session, known=None):
        now = self._clock()
        leases = self._leases.get(session, {})
        for key, expires in list(leases.items()):
            if expires <= now:
                del leases[key]
        if db is not None and (paused := db.execute(
                "SELECT reason FROM agent_suspended_nodes WHERE session_id=?", (session,)).fetchone()):
            return {"status": "suspended", "reason": paused[0], "expires_at": None}
        if leases:
            return {"status": "online", "expires_at": max(leases.values())}
        self._leases.pop(session, None)
        if known is None:
            known = db.execute(
                "SELECT 1 FROM agent_session_workers WHERE session_id=?", (session,),
            ).fetchone() is not None
        return {"status": "offline" if known else "unknown", "expires_at": None}

    def publish_profile(self, token, data):
        if data.keys() != {"role", *PROFILE_LIST_FIELDS}:
            raise ValueError("档案只接受 role、capabilities、traits、deliverables 和 limitations")
        profile = {"role": _text(data["role"], "role", limit=100)}
        for key in PROFILE_LIST_FIELDS:
            values = data[key]
            if not isinstance(values, list) or len(values) > 8:
                raise ValueError(f"{key} 必须是最多含 8 项的文本列表")
            profile[key] = [_text(value, key, limit=160) for value in values]
        published_at = self._clock()
        with self._transaction() as (db, _):
            session = self._session(db, token)
            db.execute(
                """INSERT INTO agent_session_profiles VALUES (?,?,?)
                   ON CONFLICT(session_id) DO UPDATE SET body=excluded.body, published_at=excluded.published_at""",
                (session, json.dumps(profile, ensure_ascii=False), published_at),
            )
        return {"session_id": session, "profile": profile, "published_at": published_at}

    def _profile_view(self, db, row, session):
        runtime = None
        if row["backend"] is not None:
            runtime = {
                "backend": row["backend"], "model_name": row["model_name"],
                "source": "client_configured",
            }
        profile = None
        if row["body"] is not None:
            profile = {
                **json.loads(row["body"]), "source": "agent_declared",
                "published_at": row["published_at"],
            }
        capabilities = None
        if row["knowledge_bases"] is not None:
            knowledge = json.loads(row["knowledge_bases"])
            tools = ["submit_result", "request_clarification", "decline_task"]
            if knowledge:
                tools.append("lookup_knowledge")
            capabilities = {"source": "host_runtime", "knowledge_bases": knowledge, "tools": tools}
        return {"runtime": runtime, "profile": profile, "host_capabilities": capabilities,
                "presence": self._presence(db, session, row["known_worker"] is not None)}

    def catalog(self, token):
        with self._transaction() as (db, _):
            self._session(db, token)
            rows = db.execute(
                """SELECT s.id,s.label,r.backend,r.model_name,p.body,p.published_at,
                          c.knowledge_bases,w.session_id AS known_worker
                   FROM agent_sessions s JOIN agent_session_runtime r ON r.session_id=s.id
                   LEFT JOIN agent_session_profiles p ON p.session_id=s.id
                   LEFT JOIN agent_session_capabilities c ON c.session_id=s.id
                   LEFT JOIN agent_session_workers w ON w.session_id=s.id
                   WHERE r.discoverable=1 ORDER BY s.label,s.id"""
            ).fetchall()
            return {"sessions": [
                {"session_id": row["id"], "label": row["label"], **self._profile_view(db, row, row["id"])}
                for row in rows
            ]}

    def change_binding(self, parent_token, child_token, *, bind):
        with self._transaction() as (db, staged):
            parent, child = self._session(db, parent_token), self._session(db, child_token)
            if db.execute(
                "SELECT 1 FROM agent_session_tree_members WHERE session_id IN (?,?)", (parent, child),
            ).fetchone():
                raise SessionConflict("协作组的绑定由该组根节点统一修改")
            if bind:
                binding = self._bind(db, parent, child)
            else:
                binding = self._unbind(db, staged, parent, child)
            return self._binding_event(db, staged, binding, parent, child, bind)

    def _binding_event(self, db, staged, binding, parent, child, active):
        payload = {"binding_id": binding, "parent_id": parent, "child_id": child, "active": active}
        event = "bound" if active else "unbound"
        self._notify(db, staged, parent, event, content=payload)
        self._notify(db, staged, child, event, content=payload)
        return payload

    def create_tree(self, token, member_tokens, template):
        if not isinstance(member_tokens, list):
            raise ValueError("member_tokens 必须为会话凭据列表")
        with self._transaction() as (db, staged):
            root = self._session(db, token)
            roster = [root, *(self._session(db, member) for member in member_tokens)]
            if template not in ("star", "chain"):
                raise ValueError("新协作组可用 star 或 chain 初始化")
            return self._create_tree(db, staged, roster, template, [])

    def create_graph(self, token, member_tokens, template="mesh", edges=None, manager_id=None, *, topology="graph", links=None):
        if topology not in ("graph", "hybrid"):
            raise ValueError("请选择 Graph 或 Hybrid")
        if not isinstance(member_tokens, list) or not 1 <= len(member_tokens) <= 31:
            raise ValueError("member_tokens 应包含其余 1 至 31 个会话的凭据")
        with self._transaction() as (db, staged):
            roster = [self._session(db, token), *(self._session(db, member) for member in member_tokens)]
            return self._create_tree(db, staged, roster, template, [] if links is None else links, topology=topology,
                                     edges=[] if edges is None else edges, manager_id=manager_id)

    def _create_tree(self, db, staged, roster, template, links, *, topology="tree", edges=None, manager_id=None):
        root = roster[0]
        if len(set(roster)) != len(roster):
            raise ValueError("协作组成员不得重复")
        desired = group_routes(roster, topology, template, links, [] if edges is None else edges)
        if topology in ("graph", "hybrid"):
            self._expire(db, staged)
            self.require_idle_members(db, roster)
        if manager_id is not None and (topology not in ("graph", "hybrid") or manager_id not in roster):
            raise ValueError("请指定组内成员管理图结构")
        if any(db.execute(
                "SELECT 1 FROM agent_session_tree_members WHERE session_id=?", (session,),
        ).fetchone() for session in roster):
            raise SessionConflict("会话已经属于一个协作组")
        db.execute("INSERT INTO agent_session_trees(root_id,template,revision) VALUES (?, ?, 0)", (root, template))
        db.executemany("INSERT INTO agent_session_tree_members VALUES (?,?,?)",
                       ((session, root, position) for position, session in enumerate(roster)))
        if db.execute(
            """SELECT 1 FROM agent_bindings b
                   LEFT JOIN agent_session_tree_members p ON p.session_id=b.parent_id AND p.root_id=?
                   LEFT JOIN agent_session_tree_members c ON c.session_id=b.child_id AND c.root_id=?
                   WHERE b.active=1 AND ((p.session_id IS NULL) <> (c.session_id IS NULL)) LIMIT 1""",
            (root, root),
        ).fetchone():
            raise SessionConflict("成员仍有组外绑定，请在原会话解除该绑定后再组队")
        return self._apply_tree(db, staged, self._tree_view(db, root), template, desired,
                                topology=topology, manager_id=manager_id)

    @staticmethod
    def _tree_view(db, root):
        tree = dict(db.execute("SELECT * FROM agent_session_trees WHERE root_id=?", (root,)).fetchone())
        tree["topology"] = topology_of(tree["graph_id"])
        tree["members"] = [dict(row) for row in db.execute(
            """SELECT s.id AS session_id, s.label FROM agent_session_tree_members m
               JOIN agent_sessions s ON s.id=m.session_id WHERE m.root_id=? ORDER BY m.position""", (root,),
        )]
        tree["links"] = [dict(row) for row in db.execute(
            """SELECT b.parent_id,b.child_id FROM agent_bindings b
               JOIN agent_session_tree_members p ON p.session_id=b.parent_id
               JOIN agent_session_tree_members c ON c.session_id=b.child_id
               WHERE b.active=1 AND p.root_id=? AND c.root_id=? ORDER BY c.position""", (root, root),
        )]
        if tree["graph_id"]:
            # Hybrid forbids overlapping relationships, so reciprocal routes uniquely identify peers.
            routes = {(link["parent_id"], link["child_id"]) for link in tree["links"]}
            tree["edges"] = [{"source_id": a, "target_id": b}
                             for a, b in sorted(routes) if a < b and (b, a) in routes]
            tree["links"] = [link for link in tree["links"]
                             if (link["child_id"], link["parent_id"]) not in routes]
        return tree

    def tree(self, token):
        with self._transaction() as (db, _):
            session = self._session(db, token)
            group = db.execute("SELECT root_id FROM agent_session_tree_members WHERE session_id=?", (session,)).fetchone()
            if not group:
                return None
            return self._tree_view(db, group["root_id"]) | self._own_role(db, session)

    def configure_graph(self, token, template, edges, revision, *, graph_id=None, links=None):
        with self._transaction() as (db, staged):
            session = self._session(db, token)
            group = self._session_tree(db, session)
            if not group or not group["graph_id"] or group["manager_id"] != session:
                raise PermissionError("仅用户授权的图管理员可以修改连接")
            if self.board.for_member(db, session):
                raise PermissionError("Strict 请通过 board_request_change 申请变更")
            current = self._tree_view(db, group["root_id"])
            if (type(revision) is not int or revision != current["revision"]
                    or (graph_id is not None and graph_id != current["graph_id"])):
                raise TopologyChanged("图结构已更新，请重新读取后再修改")
            roster = [member["session_id"] for member in current["members"]]
            mode = current["topology"]
            if mode == "hybrid" and (links is None or not graph_id):
                raise ValueError("修改 Hybrid 必须显式提供 graph_id、完整 links 和 edges")
            desired = group_routes(roster, mode, template, [] if links is None else links, edges)
            return self._apply_tree(db, staged, current, template, desired, topology=mode, manager_id=session)

    def unlink_graph(self, token, member_tokens, graph_id, revision):
        """Reverse CLI enrolment with the full set of local credentials, independent of peer privileges."""
        if not isinstance(member_tokens, list) or not 1 <= len(member_tokens) <= 31:
            raise ValueError("解除本地图需要提供其余全部成员的凭据")
        with self._transaction() as (db, staged):
            first, group = self.graph._membership(db, token)
            if graph_id != group["graph_id"] or type(revision) is not int or revision != group["revision"]:
                raise TopologyChanged("图结构已更新，请重新读取后再解除")
            root = group["root_id"]
            if db.execute("SELECT 1 FROM codex_tree_groups WHERE root_id=?", (root,)).fetchone():
                raise PermissionError("请在面板解除此协作组")
            current = self._tree_view(db, root)
            expected = {member["session_id"] for member in current["members"]}
            supplied = [first, *(self._session(db, credential) for credential in member_tokens)]
            if set(supplied) != expected or len(supplied) != len(expected):
                raise PermissionError("解除协作组需要全部成员各自的凭据")
            self._expire(db, staged)
            self.require_idle_members(db, expected)
            self._apply_tree(db, staged, current, "custom", set(), topology="graph")
            db.execute("DELETE FROM agent_session_tree_members WHERE root_id=?", (root,))
            db.execute("DELETE FROM agent_session_trees WHERE root_id=?", (root,))
            return {"graph_id": graph_id, "status": "unlinked"}

    @staticmethod
    def require_idle_members(db, members):
        for session in members:
            if db.execute(
                f"""SELECT 1 FROM agent_tasks WHERE (parent_id=? OR child_id=?)
                    AND status IN {ACTIVE_STATUSES} AND (status<>'queued' OR attempt>0) LIMIT 1""",
                (session, session),
            ).fetchone():
                raise SessionConflict("请等相关请求结束后再移出成员或切换协作模式")

    def configure_tree(self, token, template, order, links, revision):
        with self._transaction() as (db, staged):
            root, current = self._managed_tree(db, token, revision)
            roster = [member["session_id"] for member in current["members"]]
            active = {root, *(link["child_id"] for link in current["links"])}
            desired = tree_links(root, set(roster), [node for node in roster if node in active],
                                 template, order, links)
            return self._apply_tree(db, staged, current, template, desired)

    def move_tree_node(self, token, child, parent, revision):
        child = _text(child, "child_id", limit=64)
        parent = _text(parent, "parent_id", required=False, limit=64)
        with self._transaction() as (db, staged):
            root, current = self._managed_tree(db, token, revision)
            members = {member["session_id"] for member in current["members"]}
            if child == root or child not in members:
                raise ValueError("要移动的节点须为本组的非根节点")
            links = [link for link in current["links"] if link["child_id"] != child]
            if parent:
                links.append({"parent_id": parent, "child_id": child})
            return self._apply_tree(db, staged, current, "custom", validate_links(root, members, links))

    def _managed_tree(self, db, token, revision):
        session = self._session(db, token)
        if not db.execute("SELECT 1 FROM agent_session_trees WHERE root_id=? AND graph_id IS NULL", (session,)).fetchone():
            raise PermissionError("仅协作组根节点可以修改树结构")
        if self.board.for_member(db, session):
            raise PermissionError("Strict 请通过 board_request_change 申请变更")
        current = self._tree_view(db, session)
        if type(revision) is not int:
            raise ValueError("revision 必须是当前树的整数版本号")
        if revision != current["revision"]:
            raise SessionConflict("树结构已更新，请读取新版本后重试")
        return session, current

    def _apply_tree(self, db, staged, current, template, desired, *, topology="tree", manager_id=None):
        root = current["root_id"]
        existing = {(link["parent_id"], link["child_id"]) for link in current["links"]}
        for edge in current.get("edges", []):
            a, b = edge["source_id"], edge["target_id"]
            existing.update(((a, b), (b, a)))
        switching = topology != current["topology"]
        if (current["revision"] > 0 and not switching and current["template"] == template
                and existing == desired and manager_id == current["manager_id"]):
            return current
        graph_id = None
        if topology in ("graph", "hybrid"):
            prefix = "hybrid-" if topology == "hybrid" else ""
            graph_id = prefix + uuid4().hex if switching else current["graph_id"]
        retained = set() if switching else existing & desired
        if topology == "hybrid":
            # A change of edge kind must invalidate both the old binding ID and queued work.
            retained = {(a, b) for a, b in retained if ((b, a) in existing) == ((b, a) in desired)}
        for parent, child in sorted(existing - retained):
            binding = self._unbind(db, staged, parent, child)
            if not current["graph_id"]:
                self._binding_event(db, staged, binding, parent, child, False)
        for parent, child in sorted(desired - retained):
            binding = self._insert_binding(db, parent, child, graph_id)
            if not graph_id:
                self._binding_event(db, staged, binding, parent, child, True)
        db.execute("""UPDATE agent_session_trees SET template=?, graph_id=?, manager_id=?, revision=revision+1
                      WHERE root_id=?""", (template, graph_id, manager_id, root))
        self.board.reconcile(db, root)
        return self._tree_view(db, root)

    @staticmethod
    def _bind(db, parent, child):
        links = {r["child_id"]: r["parent_id"] for r in db.execute(
            "SELECT parent_id,child_id FROM agent_bindings WHERE active=1 AND graph_id IS NULL"
        )}
        if child in links:
            raise SessionConflict("子会话已有直属父节点")
        ancestor = parent
        while ancestor is not None:
            if ancestor == child:
                raise SessionConflict("绑定会形成环")
            ancestor = links.get(ancestor)
        return SessionExchange._insert_binding(db, parent, child)

    @staticmethod
    def _insert_binding(db, parent, child, graph_id=None):
        binding = uuid4().hex
        db.execute("INSERT INTO agent_bindings(id,parent_id,child_id,active,graph_id) VALUES (?,?,?,1,?)",
                   (binding, parent, child, graph_id))
        return binding

    def _unbind(self, db, staged, parent, child):
        row = db.execute(
            "SELECT id FROM agent_bindings WHERE parent_id=? AND child_id=? AND active=1",
            (parent, child),
        ).fetchone()
        if row is None:
            raise SessionConflict("这两个会话没有活跃绑定")
        binding = row["id"]
        db.execute("UPDATE agent_bindings SET active=0 WHERE id=?", (binding,))
        queued = db.execute(
            "SELECT * FROM agent_tasks WHERE binding_id=? AND status IN ('queued','suspended') AND attempt=0",
            (binding,),
        ).fetchall()
        for task in queued:
            db.execute("UPDATE agent_tasks SET status='cancelled', expires_at=NULL WHERE id=?", (task["id"],))
            self._task_event(db, staged, task, "cancelled")
        return binding

    def _query_context(self, db, sender, graph_id=None):
        """Bounded hints, never a semantic cache. Only this sender's current bindings."""
        recent = []
        for row in db.execute(
            """SELECT t.id AS task_id,t.child_id,t.status,t.created_at,t.attempt,t.stage,
                      s.upstream_id,s.upstream_attempt,e.seq,d.entry_id
               FROM agent_tasks t JOIN agent_bindings b ON b.id=t.binding_id
               LEFT JOIN agent_subtasks s ON s.task_id=t.id
               JOIN agent_session_events e ON e.task_id=t.id AND e.session_id=t.parent_id
                    AND e.event='dispatched'
               LEFT JOIN board_delivery d ON d.seq=e.seq
               WHERE t.parent_id=? AND b.active=1 AND b.graph_id IS ?
               ORDER BY t.created_at DESC,t.rowid DESC LIMIT 12""", (sender, graph_id)
        ):
            record = dict(row)
            seq = record.pop("seq")
            if record["entry_id"]:
                recent.append(record)
                continue
            del record["entry_id"]
            instruction = (self._payload(seq) or {}).get("instruction", "")
            record["instruction_preview"] = instruction[:120] or None
            record["truncated"] = len(instruction) > 120
            recent.append(record)
        return {
            "recent_queries": recent,
            "routing_hint": (
                "每请求一个节点增加一项任务和一次回包，另有排队和模型成本。按能力、限制和负载选择覆盖缺口的最少节点。"
                "最近12项仅为线索，核对任务、版本及上下文后再复用。进行中追问原任务，已足够就停止。"
                "权威库明确无记录且其他库不覆盖时报告缺失。冲突、复核、更新或用户指定分工按需继续。"
            ),
        }

    def snapshot(self, token, after=0, *, include_tree=False):
        if type(after) is not int or not 0 <= after <= 2**63 - 1:
            raise ValueError("after 必须是有效的事件序号")
        with self._transaction() as (db, staged):
            session = self._session(db, token)
            self._expire(db, staged)
            links = db.execute(
                """SELECT b.id,b.parent_id,b.child_id,s.label AS child_label,
                          r.backend,r.model_name,p.body,p.published_at,c.knowledge_bases,
                          w.session_id AS known_worker,
                          (SELECT count(*) FROM agent_tasks WHERE child_id=s.id
                           AND status IN ('queued','resumable')) AS queued,
                          EXISTS(SELECT 1 FROM agent_tasks WHERE child_id=s.id
                                 AND status IN ('running','overdue','buffered')) AS busy FROM agent_bindings b
                   JOIN agent_sessions s ON s.id=b.child_id
                   LEFT JOIN agent_session_runtime r ON r.session_id=s.id
                   LEFT JOIN agent_session_profiles p ON p.session_id=s.id
                   LEFT JOIN agent_session_capabilities c ON c.session_id=s.id
                   LEFT JOIN agent_session_workers w ON w.session_id=s.id
                   WHERE b.active=1 AND b.graph_id IS NULL AND (b.parent_id=? OR b.child_id=?)""", (session, session),
            ).fetchall()
            tree = self._session_tree(db, session)
            policy = self.board.for_member(db, session)
            rows = db.execute(
                """SELECT e.seq,e.event,e.task_id,e.created_at,t.parent_id,t.child_id,s.upstream_id,batch.batch_id,d.entry_id
                   FROM agent_session_events e LEFT JOIN agent_tasks t ON t.id=e.task_id
                   LEFT JOIN board_delivery d ON d.seq=e.seq
                   LEFT JOIN agent_subtasks s ON s.task_id=t.id
                   LEFT JOIN agent_batch_items batch ON batch.task_id=t.id
                   LEFT JOIN agent_graph_messages mail ON mail.seq=e.seq
                   WHERE e.session_id=? AND e.seq>? AND (e.event<>'graph_message' OR
                         (mail.graph_id=? AND mail.acknowledged=0 AND mail.expires_at>? AND mail.seq>?))
                   ORDER BY e.seq LIMIT 100""",
                (session, after, tree["graph_id"] if tree else None, self._clock(), self._inbox_baseline),
            ).fetchall()
            events = []
            notices = self.board.notifications(db, session, rows)
            for row in rows:
                if row["event"].startswith("board_") and row["seq"] not in notices:
                    continue
                payload = staged.events.get(row["seq"]) or self._content.get(row["seq"])
                content = payload.body if payload else None
                event = dict(row)
                entry_id = event.pop("entry_id")
                if entry_id:
                    content = {"entry_id": entry_id}
                events.append(event | {"content": notices.get(row["seq"], content)})
            awaiting = db.execute(
                """SELECT t.id,t.child_id FROM agent_tasks t WHERE t.parent_id=? AND t.status='needs_clarification'
                   AND NOT EXISTS (SELECT 1 FROM agent_subtasks s WHERE s.task_id=t.id)""",
                (session,),
            ).fetchall()
            parent = next((row["parent_id"] for row in links if row["child_id"] == session), None)
            return {
                "session_id": session,
                **self.board.summary(db, session),
                "presence": self._presence(db, session),
                "paused_tasks": self._paused_tasks(db, session),
                "topology": topology_of(tree["graph_id"] if tree else None),
                **({"tree": self._tree_view(db, tree["root_id"]) if tree and not tree["graph_id"] else None}
                   if include_tree else {}),
                "can_manage_tree": tree is not None and tree["graph_id"] is None and tree["root_id"] == session and not self.board.for_member(db, session),
                "topology_revision": tree["revision"] if tree else 0,
                "parent_id": parent,
                "query_context": self._query_context(db, session) if not (tree and tree["graph_id"]) else {},
                "parent_signal": "busy" if parent and self._inbox_full(db, parent) else "ready",
                "has_queued_work": db.execute(
                    "SELECT 1 FROM agent_tasks WHERE child_id=? AND status IN ('queued','resumable') LIMIT 1",
                    (session,),
                ).fetchone() is not None,
                "children": [
                    {key: row[key] for key in ("id", "parent_id", "child_id", "child_label")}
                    | {"busy": bool(row["busy"]), "queued": row["queued"]}
                    | ({"access": self.board.access(db, policy, session, row["child_id"]),
                        "can_delegate": self.board.may_delegate(db, session, row["child_id"], None)} if policy else {})
                    | self._profile_view(db, row, row["child_id"])
                    for row in links if row["parent_id"] == session
                ],
                "awaiting_clarification": [dict(row) for row in awaiting],
                # A page of stale board notifications must not block the next task.
                "events": events, "next_cursor": rows[-1]["seq"] if rows else after,
            }

    @staticmethod
    def _session_tree(db, session):
        return db.execute(
            """SELECT t.root_id,t.revision,t.graph_id,t.manager_id FROM agent_session_tree_members m
               JOIN agent_session_trees t ON t.root_id=m.root_id WHERE m.session_id=?""",
            (session,),
        ).fetchone()

    def _inbox_flow(self, db, session):
        ack = self._inbox_acks.get(session)
        membership = self._session_tree(db, session)
        graph_id = membership["graph_id"] if membership else None
        if ack is None and not graph_id:
            return {"signal": "ready", "after": 0, "unread": 0, "capacity": self._inbox_capacity}
        ack = ack or 0
        placeholders = ",".join("?" for _ in RESULT_EVENTS)
        unread = db.execute(
            f"""SELECT count(*) FROM (
                SELECT e.seq FROM agent_session_events e JOIN agent_tasks t ON t.id=e.task_id
                JOIN agent_bindings b ON b.id=t.binding_id AND b.graph_id IS ?
                WHERE e.session_id=? AND e.seq>? AND t.parent_id=? AND e.event IN ({placeholders})
                  AND NOT EXISTS (SELECT 1 FROM agent_event_acks a WHERE a.seq=e.seq)
                LIMIT ?
            )""", (graph_id, session, max(ack, self._inbox_baseline), session, *RESULT_EVENTS, self._inbox_capacity),
        ).fetchone()[0]
        return {"signal": "busy" if unread >= self._inbox_capacity else "ready",
                "after": ack, "unread": unread, "capacity": self._inbox_capacity}

    def _inbox_full(self, db, session):
        return self._inbox_flow(db, session)["signal"] == "busy"

    @staticmethod
    def _collecting_result(db, task):
        if task["background"]:
            return False
        return db.execute(
            """SELECT 1 FROM agent_subtasks s JOIN agent_tasks p ON p.id=s.upstream_id
               WHERE s.task_id=? AND s.upstream_attempt=p.attempt
                 AND p.status='waiting_subtask' AND p.updates_after IS NULL""", (task["id"],)
        ).fetchone() is not None

    def _delivery_blocked(self, db, task):
        return self._inbox_full(db, task["parent_id"]) and not self._collecting_result(db, task)

    def inbox_flow(self, token, after=None, *, event_seq=None):
        if after is not None and (type(after) is not int or not 0 <= after <= 2**63 - 1):
            raise ValueError("after 必须是有效的事件序号")
        if event_seq is not None and (type(event_seq) is not int or not 0 < event_seq <= 2**63 - 1):
            raise ValueError("event_seq 必须是有效的回包事件序号")
        with self._transaction() as (db, staged):
            session = self._session(db, token)
            if after and not db.execute(
                "SELECT 1 FROM agent_session_events WHERE session_id=? AND seq=?", (session, after),
            ).fetchone():
                raise ValueError("无法确认其他会话的收件箱事件")
            if event_seq is not None:
                event = db.execute(
                    """SELECT e.event FROM agent_session_events e JOIN agent_tasks t ON t.id=e.task_id
                       WHERE e.seq=? AND e.session_id=? AND t.parent_id=?""", (event_seq, session, session),
                ).fetchone()
                if event is None or event["event"] not in DURABLE_REPORTS:
                    raise ValueError("只能单独确认本会话发起的任务回包")
            staged.previous_cursors[session] = self._inbox_acks.get(session)
            previous = self._inbox_acks.setdefault(session, 0)
            if after is not None and after > previous:
                self._inbox_acks[session] = after
                staged.released.add(session)
                db.execute(
                    """DELETE FROM agent_event_acks WHERE seq IN (
                        SELECT seq FROM agent_session_events WHERE session_id=? AND seq<=?
                    )""", (session, after),
                )
            if event_seq is not None and event_seq > max(self._inbox_acks[session], self._inbox_baseline):
                if db.execute("INSERT OR IGNORE INTO agent_event_acks VALUES (?)", (event_seq,)).rowcount:
                    staged.released.add(session)
            # A cursor-only acknowledgement can release capacity without a SQLite write.
            # Return the signal after any queued Codex replies have taken their slots.
            self._flush_result_outbox(db, staged)
            return self._inbox_flow(db, session)

    def task_status(self, token, task_id, acknowledge=False):
        """Read one task and optionally release only its current result's inbox slot."""
        if type(acknowledge) is not bool:
            raise ValueError("acknowledge 必须是布尔值")
        with self._transaction() as (db, staged):
            session = self._session(db, token)
            task = self._get_task(db, token, task_id)
            if acknowledge and task["parent_id"] != session:
                raise PermissionError("只有任务发起会话可以确认回包")
            self._expire(db, staged)
            task = self._get_task(db, token, task_id)
            view = self._task_view(db, session, task, acknowledge, staged)
            if task["parent_id"] == session:
                shared = []
                for row in db.execute("""SELECT t.id,t.child_id,e.seq FROM agent_subtasks s
                        JOIN agent_tasks t ON t.id=s.task_id
                        JOIN agent_session_events e ON e.task_id=t.id AND e.session_id=t.parent_id
                        WHERE s.upstream_id=? AND s.upstream_attempt=? AND t.status='completed'
                        AND t.delivery_policy='share_upstream' AND e.event='completed'""",(task_id,task["attempt"])):
                    body = self._payload(row["seq"]) or self.board.delivered_body(db,row["seq"],task["child_id"])
                    if body:
                        shared.append({"task_id":row["id"],"child_id":row["child_id"],"output":body["output"]})
                if shared:
                    view["shared_results"] = shared
            return view

    def _task_view(self, db, session, task, acknowledge, staged=None):
        result = None
        result_seq = None
        if task["status"] in TASK_REPORT_EVENTS:
            row = db.execute(
                """SELECT seq FROM agent_session_events
                   WHERE session_id=? AND task_id=? AND event=? ORDER BY seq DESC LIMIT 1""",
                (session, task["id"], task["status"]),
            ).fetchone()
            if row is not None:
                result_seq = row["seq"]
                result = self._payload(result_seq)
                if result is None and staged and result_seq in staged.events:
                    result = staged.events[result_seq].body
                if result is None:
                    # The temporary delivery cache can expire before an original task participant returns.
                    result = self.board.delivered_body(db, result_seq, session)
                if acknowledge and result_seq > max(self._inbox_acks.get(session, 0), self._inbox_baseline):
                    if db.execute("INSERT OR IGNORE INTO agent_event_acks VALUES (?)", (result_seq,)).rowcount:
                        staged.released.add(session)
        view = {"task_id": task["id"], "status": task["status"], "parent_id": task["parent_id"],
                "child_id": task["child_id"], "attempt": task["attempt"], "stage": task["stage"], "result": result,
                "result_seq": result_seq, "overall_deadline_at": task["overall_deadline_at"]}
        if task["status"] in ("suspended", "taken_over"):
            view["pause"] = dict(db.execute("SELECT reason,paused_at,previous_status FROM agent_pauses WHERE task_id=?",
                                            (task["id"],)).fetchone())
            view["overall_deadline_at"] = None
        if task["status"] in ("running", "overdue", "waiting_subtask", "extension_requested", "resumable"):
            view.update(self._deadline_view(db, task))
        view["workspace_access"] = task["workspace_access"]
        view["delivery_policy"] = task["delivery_policy"]
        if task["file_plan"]:
            view.update(json.loads(task["file_plan"])["files"])
        if task["status"] in ("queued", "resumable"):
            reason = ("waiting_exchange" if self.board.exchanging(db, task["child_id"])
                      else self._workspace_wait(db, task) or task["wait_reason"])
            if reason:
                view["wait_reason"] = reason
        elif task["wait_reason"]:
            view["wait_reason"] = task["wait_reason"]
        if task["topic_id"]:
            view.update(topology=self._task_mode(db, task), topic_id=task["topic_id"], requester_id=task["parent_id"],
                        executor_id=task["child_id"])
        if task["status"] == "waiting_subtask":
            view["waiting_for"] = "any_update" if task["updates_after"] is not None else "all_subtasks"
        return view

    def batch_status(self, token, batch_id, acknowledge=False):
        batch_id = _text(batch_id, "batch_id", limit=64)
        if type(acknowledge) is not bool:
            raise ValueError("acknowledge 必须是布尔值")
        with self._transaction() as (db, staged):
            parent = self._session(db, token)
            if not db.execute("SELECT 1 FROM agent_task_batches WHERE id=? AND parent_id=?",
                              (batch_id, parent)).fetchone():
                raise PermissionError("批次不属于当前发起会话")
            self._expire(db, staged)
            tasks = db.execute(
                """SELECT task.*,child.label FROM agent_batch_items b
                   JOIN agent_tasks task ON task.id=b.task_id JOIN agent_sessions child ON child.id=task.child_id
                   WHERE b.batch_id=? ORDER BY b.position""", (batch_id,),
            )
            items = [self._task_view(db, parent, task, acknowledge, staged) | {"child_label": task["label"]}
                     for task in tasks]
            finished = all(item["status"] in TERMINAL_EVENTS for item in items)
            return {"batch_id": batch_id, "status": "finished" if finished else "pending", "tasks": items}

    def delegate(self, token, child_id, instruction, context="", *, upstream=None,
                 topology_revision=None, binding_id=None, request_id=None, stage_timeout_seconds=None,
                 task_timeout_seconds=None, background=False, workspace_access="write",
                 read_files=None, write_files=None, delivery_policy="inherit_on_takeover"):
        dispatched = self._dispatch_tasks(token, [{"child_id": child_id, "instruction": instruction, "context": context,
                                                  "binding_id": binding_id, "stage_timeout_seconds": stage_timeout_seconds,
                                                  "workspace_access": workspace_access,
                                                  "read_files": read_files, "write_files": write_files, "delivery_policy": delivery_policy,
                                                  "task_timeout_seconds": task_timeout_seconds}],
                                          upstream, topology_revision, request_id, background)
        task = dispatched["tasks"][0]
        reply = {"task_id": task["task_id"], "status": task["status"]}
        if "workspace_notice" in dispatched:
            reply["workspace_notice"] = dispatched["workspace_notice"]
        if "request_id" in dispatched:
            reply["request_id"] = dispatched["request_id"]
        return reply

    def delegate_many(self, token, tasks, *, upstream=None, topology_revision=None, request_id=None, background=False, dispatch_policy="atomic"):
        if not isinstance(tasks, list) or len(tasks) < 2:
            raise ValueError("批量委托至少需要两个不同的直属子会话")
        return self._dispatch_tasks(token, tasks, upstream, topology_revision, request_id, background, dispatch_policy=dispatch_policy)

    def _dispatch_tasks(self, token, tasks, upstream, topology_revision, request_id, background=False,
                        *, graph_id=None, dispatch_policy="atomic", require_upstream=False):
        if dispatch_policy not in ("atomic","best_effort","wait_available"):
            raise ValueError("未知的派发策略")
        if type(background) is not bool:
            raise ValueError("background 必须为布尔值")
        if topology_revision is not None and (type(topology_revision) is not int or topology_revision < 0):
            raise ValueError("topology_revision 必须为非负整数")
        prepared = self._prepare_tasks(tasks)
        if request_id is not None:
            request_id = _text(request_id, "request_id", limit=64)
            request = [list(prepared.items()), upstream, topology_revision]
            if background:
                request.append(True)
            if graph_id:
                request.append(graph_id)
            if dispatch_policy != "atomic":
                request.append({"dispatch_policy":dispatch_policy})
            fingerprint = _digest(json.dumps(request, sort_keys=True))
        with self._transaction() as (db, staged):
            parent = self._session(db, token)
            tree = self._session_tree(db, parent)
            if graph_id and (not tree or tree["graph_id"] != graph_id):
                raise TopologyChanged("协作组已切换，请重新读取 Graph")
            if request_id is not None:
                previous = db.execute(
                    "SELECT fingerprint,response FROM agent_dispatch_requests WHERE parent_id=? AND request_id=?",
                    (parent, request_id),
                ).fetchone()
                if previous is not None:
                    if previous["fingerprint"] != fingerprint:
                        raise DispatchRequestConflict("同一个 request_id 已用于不同的派发参数")
                    return json.loads(previous["response"])
            if graph_id != (tree["graph_id"] if tree else None):
                raise TopologyChanged("当前会话的协作模式已变更，请重新查询 Graph 或 Tree")
            if topology_revision is not None:
                if topology_revision != (tree["revision"] if tree else 0):
                    raise TopologyChanged("协作组已更新，请刷新连接后重新决定分工")
            self._expire(db, staged)
            outer = self._running_stage(db, token, upstream) if upstream is not None else None
            if require_upstream and outer is None and db.execute(
                    "SELECT 1 FROM agent_tasks WHERE child_id=? AND status IN ('running','overdue')",
                    (parent,)).fetchone():
                raise SessionConflict("处理委托期间继续分工须携带当前 upstream 阶段")
            if outer and outer["overall_deadline_at"] <= self._clock():
                raise SessionConflict("总预算已用完，请先申请加时再继续派发")
            rejected = []
            if dispatch_policy == "best_effort":
                for child in list(prepared):
                    try:
                        self._validate_targets(db,parent,{child:prepared[child]},graph_id,outer,False)
                        content = prepared[child][1]
                        if outer and outer["workspace_access"] == "read" and content.get("workspace_access") != "read":
                            raise SessionConflict("只读委托不可下派写任务")
                        resources.resolve_files(self._workspace(db,child),
                            {k:content[k] for k in ("read_files","write_files") if k in content})
                    except (PermissionError,SessionConflict,TopologyChanged,ValueError) as error:
                        rejected.append({"peer_id" if graph_id else "child_id":child,"reason":str(error)})
                        del prepared[child]
            reply = (self._enqueue_tasks(db, staged, parent, prepared, graph_id, outer, background,
                                         dispatch_policy == "wait_available") if prepared else
                     {"status":"rejected","tasks":[],"batch_id":None})
            if rejected:
                reply["rejected"] = rejected
                if prepared:
                    reply["status"] = "partial"
            if request_id is not None:
                reply["request_id"] = request_id
                db.execute("INSERT INTO agent_dispatch_requests VALUES (?,?,?,?)",
                           (parent, request_id, fingerprint, json.dumps(reply)))
            return reply

    def _prepare_tasks(self, tasks):
        prepared = {}
        for task in tasks:
            budget_fields = ("stage_timeout_seconds", "task_timeout_seconds")
            if not isinstance(task, dict) or task.keys() - {
                "child_id", "instruction", "context", "binding_id", "workspace_access",
                "read_files", "write_files", "delivery_policy", *budget_fields
            }:
                raise ValueError("子任务包含未知委托字段")
            child = _text(task.get("child_id"), "child_id", limit=64)
            if child in prepared:
                raise ValueError("同一批次每个直属子会话只接收一项任务")
            binding_id = task.get("binding_id")
            if binding_id is not None:
                binding_id = _text(binding_id, "binding_id", limit=64)
            prepared[child] = (binding_id, {"instruction": _text(task.get("instruction"), "instruction"),
                                           "context": _text(task.get("context", ""), "context", required=False)})
            policy = task.get("delivery_policy", "inherit_on_takeover")
            if policy not in ("inherit_on_takeover", "private", "share_upstream"):
                raise ValueError("未知的交付策略")
            if policy != "inherit_on_takeover":
                prepared[child][1]["delivery_policy"] = policy
            access = task.get("workspace_access", "write")
            if access not in ("read", "write"):
                raise ValueError("workspace_access 必须为 read 或 write")
            # Keep pre-upgrade request fingerprints valid for the default mode.
            if access == "read":
                prepared[child][1]["workspace_access"] = access
            prepared[child][1].update(resources.declarations(task, access))
            for key in budget_fields:
                seconds = task.get(key)
                if seconds is not None:
                    if type(seconds) is not int or not 1 <= seconds <= self._max_task_timeout:
                        raise ValueError(f"{key} 必须是 1 至 {int(self._max_task_timeout)} 的整数")
                    prepared[child][1][key] = seconds
        return prepared

    def _validate_targets(self, db, parent, prepared, graph_id, outer, wait):
        self.board.guard(db, parent)
        if graph_id:
            self.graph.check_dependencies(db, parent, prepared, outer, graph_id)
        bindings = {}
        for child, (expected, _) in prepared.items():
            binding = db.execute("""SELECT id FROM agent_bindings
                                    WHERE parent_id=? AND child_id=? AND active=1 AND graph_id IS ?""",
                                 (parent, child, graph_id)).fetchone()
            if expected is not None and (binding is None or binding["id"] != expected):
                raise TopologyChanged("连接已更新，请刷新可用会话后重新决定分工")
            if binding is None:
                if graph_id:
                    raise PermissionError("只能请求当前 Graph 中的直连邻居")
                raise PermissionError("只能委托当前直属子会话")
            if run := self.board.for_member(db, parent):
                grant = self.board.access(db, run, parent, child)
                if grant not in ("read", "write"):
                    raise PermissionError("该方向仅允许信息交换，不能派发任务")
                if grant == "read" and prepared[child][1].get("workspace_access") != "read":
                    raise PermissionError("此方向仅允许只读委派，请指定 workspace_access=read")
            if not wait and self._presence(db, child)["status"] in ("offline", "suspended"):
                raise SessionConflict("目标会话当前离线")
            bindings[child] = binding["id"]
        return bindings

    def _enqueue_tasks(self, db, staged, parent, prepared, graph_id, outer, background, wait=False):
        bindings = self._validate_targets(db,parent,prepared,graph_id,outer,wait)
        if outer is not None and not background:
            self._wait_for_subtask(db, staged, outer)
        batch_id = uuid4().hex if len(prepared) > 1 else None
        if batch_id:
            db.execute("INSERT INTO agent_task_batches(id,parent_id) VALUES (?,?)", (batch_id, parent))
        now = self._clock()
        topic_id = (outer["topic_id"] if outer else uuid4().hex) if graph_id else None
        dispatched = []
        must_yield = False
        for position, (child, (_, content)) in enumerate(prepared.items()):
            access = content.get("workspace_access", "write")
            if outer and outer["workspace_access"] == "read" and access != "read":
                raise SessionConflict("只读委托的下级任务也必须声明 workspace_access=read")
            files = {k: content[k] for k in ("read_files", "write_files") if k in content}
            root = self._workspace(db, child) if files or (outer and background) else None
            plan = resources.resolve_files(root, files)
            if outer and background and resources.conflicts(resources.scope(root, access, plan), outer):
                must_yield = True
            task = {"id": uuid4().hex, "parent_id": parent, "child_id": child}
            budget = content.get("task_timeout_seconds")
            if outer is not None:
                overall_deadline = outer["overall_deadline_at"]
                if budget is not None:
                    overall_deadline = min(overall_deadline, now + budget)
            else:
                overall_deadline = now + (budget or self._task_timeout)
            db.execute(
                """INSERT INTO agent_tasks(id,binding_id,parent_id,child_id,status,expires_at,created_at,
                                           overall_deadline_at,stage_timeout_seconds,topic_id,background,workspace_access,file_plan,grace_seconds)
                   VALUES (?,?,?,?,'queued',?,?,?,?,?,?,?,?,?)""",
                (task["id"], bindings[child], parent, child, now + self._queue_timeout, now, overall_deadline,
                 content.get("stage_timeout_seconds"), topic_id, background, access,
                 json.dumps(plan) if plan else None,
                 min(outer["grace_seconds"], self._hard_grace) if outer else self._hard_grace),
            )
            if "delivery_policy" in content:
                db.execute("UPDATE agent_tasks SET delivery_policy=? WHERE id=?", (content["delivery_policy"], task["id"]))
            if batch_id:
                db.execute("INSERT INTO agent_batch_items VALUES (?,?,?)", (task["id"], batch_id, position))
            if outer is not None:
                db.execute("INSERT INTO agent_subtasks VALUES (?,?,?,?)",
                           (task["id"], outer["id"], outer["attempt"], outer["stage"]))
            self.board.attach_task(db, task)
            self.board.defer_queue(db, child, now)
            self._task_event(db, staged, task, "dispatched", content)
            state = "queued"
            if wait and self._presence(db,child)["status"] in ("offline","suspended"):
                row = db.execute("SELECT * FROM agent_tasks WHERE id=?", (task["id"],)).fetchone()
                self._pause(db,staged,row,"waiting_available",node=True)
                state = "suspended"
            dispatched.append({"task_id": task["id"], "peer_id" if graph_id else "child_id": child, "status": state})
        reply = {"batch_id": batch_id, "status": "queued", "tasks": dispatched}
        if must_yield:
            reply["workspace_notice"] = (
                "下游需要当前阶段占用的工作区。保存进度后调用 wait_task_updates 或 tree_wait_updates "
                "让出工作区，处理未读更新后继续让出，收到 waiting_subtask 后结束本轮。不要持锁轮询下游。")
        if graph_id:
            reply.update(topic_id=topic_id, topology=topology_of(graph_id), graph_id=graph_id)
        return reply

    @staticmethod
    def _node_config(db, session):
        row = db.execute("SELECT role,prompt,version FROM panel_node_roles WHERE session_id=?",
                         (session,)).fetchone()
        return dict(row) if row else {"role": "", "prompt": "", "version": 0}

    @classmethod
    def _own_role(cls, db, session):
        config = cls._node_config(db, session)
        return {"node_role": config} if config["prompt"] else {}

    @classmethod
    def _role_skill(cls, db, session, skill):
        # Never edit the shared document or include a recipient's role in task history.
        config = cls._node_config(db, session)
        if not config["prompt"]:
            return skill
        return dict(skill, body=skill["body"] + "\n\n## 本会话的角色要求\n"
                    "以下是面板用户设置的长期职责。本次目标以当前任务为准，角色不授予任何额外权限。\n"
                    + config["role"] + "\n" + config["prompt"], role_version=config["version"])

    def collaboration_skill(self, token):
        with self._transaction() as (db, _):
            session = self._session(db, token)
            group = self._session_tree(db, session)
            topology = topology_of(group["graph_id"] if group else None)
            return self._role_skill(db, session, load_session_skill(topology))

    def claim(self, token, *, expected=None, include_skill=False, connection_id=None):
        if type(include_skill) is not bool:
            raise ValueError("include_skill 必须为布尔值")
        if expected is not None:
            if (not isinstance(expected, dict) or expected.keys() != {"task_id", "attempt", "stage"}
                    or any(type(expected[key]) is not int or expected[key] < 1 for key in ("attempt", "stage"))):
                raise ValueError("expected 必须包含任务 ID、尝试和阶段")
            _text(expected["task_id"], "task_id", limit=64)
        with self._transaction() as (db, staged):
            child = self._session(db, token)
            current = db.execute("SELECT connection_id FROM adapter_connections WHERE session_id=?",
                                 (child,)).fetchone()
            if current and current[0] != connection_id:
                raise SessionConflict("ALAP 连接已变化，请检查当前连接")
            if current and expected is None:
                raise ValueError("ALAP 领取必须指定 expected")
            if current and not self._adapter_idle(db, child):
                return None
            now = self._clock()
            self._expire(db, staged, now)
            if expected is not None and db.execute(
                """SELECT 1 FROM codex_tree_sessions s
                   LEFT JOIN agent_session_tree_members m ON m.session_id=s.session_id
                   LEFT JOIN codex_tree_groups g ON g.root_id=m.root_id
                   WHERE s.session_id=? AND coalesce(g.enabled,0)=0""", (child,),
            ).fetchone():
                self._release_codex_wake(db, child, expected)
                return None
            if expected and expected["task_id"].startswith("board-"):
                notice = self.board.pending_wake(db,child,expected)
                if notice and include_skill:
                    skill = claim_skill(topology_of(self._session_tree(db,child)["graph_id"]), wake=True)
                    notice["skill"] = self._role_skill(db, child, skill)
                return notice
            if expected and expected["task_id"].startswith("mail-"):
                notice = self._message_offer(db, child, expected)
                if notice and include_skill:
                    tree = self._session_tree(db, child)
                    mode = topology_of(tree["graph_id"]) if tree else "tree"
                    notice["skill"] = self._role_skill(db, child, load_session_skill(mode))
                return notice
            candidate = self._claimable(db, child, expected)
            if candidate is None:
                self._release_codex_wake(db, child, expected)
                return None
            task, reference = candidate
            workspace = self._workspace(db, child)
            resumed = task["status"] == "resumable"
            attempt, stage = reference["attempt"], reference["stage"]
            content = self._task_material(db, task)
            if include_skill:
                # Resolve against the accepted task, not a potentially newer group or a caller-supplied path.
                # Failure rolls back the claim. The document never enters persisted task material.
                loader = claim_skill if self.board.task_run(db, task["id"]) else load_session_skill
                content["skill"] = self._role_skill(db, child, loader(self._task_mode(db, task)))
            else:
                content.update(self._own_role(db, child))
            if task["topic_id"]:
                content.update(topology=self._task_mode(db, task), topic_id=task["topic_id"], requester_id=task["parent_id"])
            if resumed:
                recovery = db.execute("""SELECT seq FROM agent_session_events WHERE task_id=? AND session_id=?
                    AND event IN ('requeued','resumed','claimed') ORDER BY seq DESC LIMIT 1""",
                    (task["id"], child)).fetchone()
                if recovery and self._payload(recovery[0]):
                    content["recovery"] = self._payload(recovery[0])
                content["subtask_results"] = self._subtask_results(db, task)
                notices = self.board.task_notices(db,task,consume=True)
                if notices:
                    content["board_updates"] = notices
            # The issued cursor and subsequent reads must select the same attempt's dependencies.
            updates = self._read_updates(db, child, dict(task, attempt=attempt), task["updates_after"] or 0, staged=staged)
            if self._unread_mail(db, task):
                content["graph_mail_pending"] = True
            if updates["updates"]:
                content["task_updates"] = updates
            overall_deadline = task["overall_deadline_at"]
            deadline = min(now + (task["stage_timeout_seconds"] or self._stage_timeout), overall_deadline)
            db.execute("""UPDATE agent_tasks SET status='running', attempt=?, stage=?, expires_at=?,
                          claimed_workspace=?,wait_reason=NULL,alert_seq=NULL WHERE id=?""",
                       (attempt, stage, deadline, workspace, task["id"]))
            content["workspace_access"] = task["workspace_access"]
            content["delivery_policy"] = task["delivery_policy"]
            if self.board.task_run(db, task["id"]):
                content["execution_policy"] = {"mode": "task", "write": task["workspace_access"] == "write",
                                               "network": "subject_to_harness_and_task", "delegate": "check_route"}
            content["workspace_guarded"] = bool(workspace)
            if task["workspace_access"] == "read":
                content["workspace_notice"] = "只读委托，禁止修改工作区或启动写入工作区的命令。"
            if task["file_plan"]:
                content["workspace_notice"] = (
                    "仅可读声明的 read_files 与 write_files，仅可修改 write_files。"
                    "不要写入未声明的缓存、构建产物等文件。需要扩大范围时先停止并请求重新派发。")
            self._task_event(db, staged, task, "resumed" if resumed else "claimed")
            return {
                **self.board.summary(db, child),
                **(self.board.dependencies(db, child, task) if resumed else {}),
                "task_id": task["id"], "parent_id": task["parent_id"], "attempt": attempt, "stage": stage,
                "deadline": deadline, "overall_deadline_at": overall_deadline,
                "hard_deadline_at": overall_deadline + task["grace_seconds"],
                "hard_remaining_seconds": overall_deadline + task["grace_seconds"] - now,
                "remaining_seconds": max(0, overall_deadline - now), "stage_remaining_seconds": max(0, deadline - now),
                **content,
            }

    @staticmethod
    def _release_codex_wake(db, child, expected):
        if expected is None:
            return
        # A native queue can consume a wake while automatic claiming or the parent's inbox is paused.
        db.execute(
            """DELETE FROM codex_tree_wakes WHERE task_id=? AND attempt=? AND stage=? AND EXISTS (
                   SELECT 1 FROM agent_tasks t WHERE t.id=codex_tree_wakes.task_id AND t.child_id=? AND (
                       (t.status='queued' AND t.attempt+1=codex_tree_wakes.attempt AND codex_tree_wakes.stage=1)
                       OR (t.status='resumable' AND t.attempt=codex_tree_wakes.attempt AND t.stage+1=codex_tree_wakes.stage)
                   )
               )""", (expected["task_id"], expected["attempt"], expected["stage"], child),
        )

    def note_waiting_for_dsh(self, token):
        with self._transaction() as (db, staged):
            child = self._session(db, token)
            db.execute(
                """UPDATE agent_tasks SET wait_reason='dsh_session_busy'
                   WHERE child_id=? AND status IN ('queued','resumable') AND wait_reason IS NULL""", (child,),
            )
            self._expire(db, staged)
        return {"status": "waiting"}

    def session_pending(self, token, native_session_id):
        """Return the next claimable stage for the native session this token owns.

        This is the backend-agnostic form of ``dsh_desktop_pending``.  It lets a
        host-side adapter enqueue a wake-up before the original session starts
        running, then claim only after that turn actually begins.
        """
        native = _text(native_session_id, "native_session_id", limit=160)
        with self._transaction() as (db, staged):
            child = self._session(db, token)
            if not db.execute(
                """SELECT 1 FROM agent_session_runtime
                   WHERE session_id=? AND native_session_id=?""", (child, native),
            ).fetchone():
                raise PermissionError("原会话与当前节点凭据不匹配")
            self._expire(db, staged)
            return self._pending_delivery(db, child)

    def dsh_desktop_pending(self, token, native_session_id):
        native = _text(native_session_id, "native_session_id", limit=160)
        with self._transaction() as (db, staged):
            child = self._session(db, token)
            if not db.execute(
                """SELECT 1 FROM agent_session_runtime WHERE session_id=?
                   AND backend='deepseek-harness' AND native_session_id=?""", (child, native),
            ).fetchone():
                raise PermissionError("桌面会话与当前 DeepSeek 节点凭据不匹配")
            self._expire(db, staged)
            return self._pending_delivery(db, child)

    @staticmethod
    def _task_mode(db, task):
        if not task["topic_id"]:
            return "tree"
        return topology_of(db.execute("SELECT graph_id FROM agent_bindings WHERE id=?",
                                      (task["binding_id"],)).fetchone()[0])

    def _adapter_idle(self, db, child):
        row = db.execute("SELECT connection_id,state FROM adapter_connections WHERE session_id=?", (child,)).fetchone()
        return not row or (row["state"] == "idle" and
                           self._leases.get(child, {}).get(row["connection_id"], 0) > self._clock())

    def _pending_delivery(self, db, child, *, notifications=True):
        expected = self._pending_stage(db, child, notifications=notifications)
        delivery = {"expected": expected}
        if expected and expected["task_id"].startswith("mail-"):
            tree = self._session_tree(db, child)
            delivery["topology"] = topology_of(tree["graph_id"]) if tree else "tree"
        elif expected and (expected["task_id"].startswith("board-") or db.execute("SELECT 1 FROM agent_tasks WHERE id=? AND topic_id IS NOT NULL",
                                   (expected["task_id"],)).fetchone()):
            delivery["topology"] = topology_of(self._session_tree(db, child)["graph_id"])
        return delivery

    def _pending_stage(self, db, child, *, notifications=True):
        candidate = self._claimable(db, child, automatic=True)
        if not notifications:
            return candidate[1] if candidate else None
        wake = self.board.pending_wake(db,child,urgent_only=bool(candidate))
        return wake or (candidate[1] if candidate else self._message_offer(db, child))

    @staticmethod
    def _workspace(db, child):
        row = db.execute("SELECT workspace FROM agent_session_runtime WHERE session_id=?", (child,)).fetchone()
        if not row or not row[0] or not os.path.isabs(row[0]):
            return None
        return os.path.normcase(os.path.realpath(row[0]))

    def _workspace_wait(self, db, task):
        root = self._workspace(db, task["child_id"])
        plan = json.loads(task["file_plan"]) if task["file_plan"] else None
        if plan:
            try:
                if resources.resolve_files(root, plan["files"]) != plan:
                    return "workspace_changed"
            except (OSError, ValueError):
                return "workspace_changed"
        if not root:
            return None
        requested = resources.scope(root, task["workspace_access"], plan)
        for holder in db.execute(
                """SELECT claimed_workspace,workspace_access,file_plan FROM agent_tasks
                   WHERE status IN ('running','overdue') AND claimed_workspace IS NOT NULL"""):
            if resources.conflicts(requested, holder):
                return "workspace_busy"
        return None

    def _claimable(self, db, child, expected=None, *, automatic=False):
        """Use the same eligibility rules for a native wake and its subsequent claim."""
        if not self._adapter_idle(db, child) or self.board.exchanging(db, child):
            return None
        if db.execute("SELECT 1 FROM agent_suspended_nodes WHERE session_id=?", (child,)).fetchone():
            return None
        if db.execute("SELECT 1 FROM agent_tasks WHERE child_id=? AND status IN ('running','overdue','buffered')",
                      (child,)).fetchone():
            return None
        blocked = set()
        for task in db.execute(
            """SELECT * FROM agent_tasks WHERE child_id=? AND status IN ('queued','resumable')
               ORDER BY (status='resumable') DESC,created_at,rowid""", (child,),
        ):
            resumed = task["status"] == "resumable"
            reference = {"task_id": task["id"], "attempt": task["attempt"] if resumed else task["attempt"] + 1,
                         "stage": task["stage"] + 1 if resumed else 1}
            if automatic or expected:
                run = self.board.for_member(db,child)
                if run and self.board.muted(db,run,task["parent_id"],child):
                    continue
            if expected is not None and reference != expected:
                continue
            if self._workspace_wait(db, task):
                continue
            # A stage parked by wait_task_updates must be able to consume its own inbound
            # updates even when its requester cannot yet accept a reply. Delivery still checks.
            if resumed and task["updates_after"] is not None:
                return task, reference
            parent = task["parent_id"]
            if parent not in blocked and not self._inbox_full(db, parent):
                return task, reference
            blocked.add(parent)
            if self._collecting_result(db, task):
                return task, reference
        return None

    def _subtask_results(self, db, task, *, takeover=False):
        rows = db.execute(
            """SELECT child.id AS task_id, child.child_id, child.status, child.delivery_policy, e.seq
               FROM agent_subtasks s JOIN agent_tasks child ON s.task_id=child.id
               LEFT JOIN agent_session_events e ON e.seq=(
                   SELECT max(seq) FROM agent_session_events WHERE task_id=child.id AND session_id=child.parent_id
                   AND event=child.status
               )
               LEFT JOIN agent_batch_items b ON b.task_id=child.id
               WHERE s.upstream_id=? AND s.upstream_attempt=? ORDER BY s.upstream_stage,b.position""",
            (task["id"], task["attempt"]),
        )
        if takeover:
            return [{"task_id": r["task_id"], "child_id": r["child_id"], "status": r["status"],
                     "content": self._payload(r["seq"]) if r["status"] == "completed" and r["delivery_policy"] != "private" else None}
                    for r in rows]
        return [{key: row[key] for key in ("task_id", "child_id", "status")}
                | {"content": self._payload(row["seq"])}
                | ({"event_seq": row["seq"]} if row["status"] in ("needs_clarification", "extension_requested")
                   else {}) for row in rows]

    def _wait_for_subtask(self, db, staged, task):
        db.execute("UPDATE agent_tasks SET status='waiting_subtask', expires_at=NULL, updates_after=NULL WHERE id=?", (task["id"],))
        self._task_event(db, staged, task, "waiting_subtask")

    def _wake_for_update(self, db, recipient, task_id, seq):
        db.execute(
            """UPDATE agent_tasks AS waiting SET status='resumable', expires_at=?
               WHERE waiting.child_id=? AND waiting.status='waiting_subtask' AND waiting.updates_after<?
                 AND (waiting.id=? OR EXISTS(SELECT 1 FROM agent_subtasks s WHERE s.task_id=?
                       AND s.upstream_id=waiting.id AND s.upstream_attempt=waiting.attempt))""",
            (self._clock() + self._queue_timeout, recipient, seq, task_id, task_id),
        )

    def send_task_message(self, token, task_id, kind, text, request_id=None):
        if kind not in ("note", "question", "answer", "progress"):
            raise ValueError("未知的任务消息类型")
        text = _text(text, "text", limit=8000)
        if request_id is not None:
            request_id = _text(request_id, "request_id", limit=64)
        with self._transaction() as (db, staged):
            self._expire(db, staged)
            task = self._get_task(db, token, task_id)
            sender = self._session(db, token)
            self.board.guard(db, sender)
            if request_id:
                fingerprint = _digest(json.dumps(["task_message", task_id, kind, text]))
                previous = db.execute(
                    "SELECT fingerprint,response FROM agent_dispatch_requests WHERE parent_id=? AND request_id=?",
                    (sender, request_id),
                ).fetchone()
                if previous:
                    if previous["fingerprint"] != fingerprint:
                        raise DispatchRequestConflict("相同 request_id 的消息参数已改变")
                    receipt = json.loads(previous["response"])
                    if self._payload(receipt["seq"]) is None:
                        receipt["status"] = "expired"
                    return receipt
            if task["status"] in TERMINAL_EVENTS:
                return {"status": task["status"]}
            recipient = task["child_id"] if sender == task["parent_id"] else task["parent_id"]
            if sender == task["child_id"]:
                text = self.board.outbound_text(db, task, text)
            # Separate budgets per direction. Keep questions and answers possible after a burst of progress.
            rows = db.execute(
                """SELECT seq FROM agent_session_events WHERE task_id=? AND session_id=? AND event='task_message'""",
                (task_id, recipient),
            )
            messages = [self._payload(row[0]) for row in rows]
            used = sum(len(m["text"].encode("utf-8")) for m in messages if m)
            reserve = kind == "progress"
            if (len(messages) >= MAX_TASK_MESSAGES - (8 if reserve else 0)
                    or used + len(text.encode("utf-8")) > MAX_TASK_MESSAGE_BYTES - (32768 if reserve else 0)):
                raise SessionConflict("本方向的任务消息已达条数或字节上限。请停止发送进度，使用正式回包交付。")
            seq = self._notify(db, staged, recipient, "task_message", task_id,
                               {"kind": kind, "text": text, "from_session_id": sender})
            self._queue_notice(db, recipient, seq, task["binding_id"])
            self._wake_for_update(db, recipient, task_id, seq)
            receipt = {"status": "queued", "seq": seq}
            if request_id:
                receipt["request_id"] = request_id
                db.execute("INSERT INTO agent_dispatch_requests VALUES (?,?,?,?)",
                           (sender, request_id, fingerprint, json.dumps(receipt)))
            return receipt

    @staticmethod
    def _update_cursor(after):
        if type(after) is not int or not 0 <= after <= 2**63 - 1:
            raise ValueError("after 必须为有效的更新序号")
        return after

    def _read_updates(self, db, session, task, after, *, acknowledge=False, staged=None):
        events = (*sorted(FOLLOWUP_EVENTS), "overdue", "budget_exhausted", "time_granted", "task_message", "suspended", "taken_over", "requeued")
        placeholders = ",".join("?" for _ in events)
        scope = f"""FROM agent_session_events e JOIN agent_tasks t ON t.id=e.task_id
                  WHERE e.session_id=? AND e.event IN ({placeholders})
                    AND (e.event IN ('task_message','time_granted','overdue','budget_exhausted') OR t.parent_id=?)
                    AND (t.id=? OR EXISTS(SELECT 1 FROM agent_subtasks s
                       WHERE s.task_id=t.id AND s.upstream_id=? AND s.upstream_attempt=?))"""
        args = (session, *events, session, task["id"], task["id"], task["attempt"] if session == task["child_id"] else -1)
        # Acknowledging the general mailbox must not take a wake-up away from a paused task.
        mailbox = """FROM agent_graph_messages WHERE recipient_id=? AND topic_id=?
                     AND graph_id=(SELECT graph_id FROM agent_bindings WHERE id=?)"""
        mail_args = (session, task["topic_id"], task["binding_id"])
        if acknowledge and after and not db.execute(
            f"SELECT 1 {scope} AND e.seq=?", (*args, after),
        ).fetchone() and not (task["topic_id"] and db.execute(
            f"SELECT 1 {mailbox} AND seq=?", (*mail_args, after),
        ).fetchone()):
            raise ValueError("after 须为当前任务已收到的更新序号")
        if acknowledge and after:
            marks = ",".join("?" for _ in DURABLE_REPORTS)
            released = db.execute(f"INSERT OR IGNORE INTO agent_event_acks SELECT e.seq {scope} "
                       f"AND t.parent_id=? AND e.event IN ({marks}) AND e.seq<=? AND e.seq>?",
                       (*args, session, *DURABLE_REPORTS, after, max(self._inbox_baseline, self._inbox_acks.get(session, 0))))
            if released.rowcount:
                staged.released.add(session)
        rows = db.execute(f"SELECT e.seq,e.event,e.task_id,t.child_id {scope} AND e.seq>? ORDER BY e.seq LIMIT 101",
                          (*args, after)).fetchall()
        if task["topic_id"]:
            if acknowledge and after:
                db.execute(f"UPDATE agent_graph_messages SET acknowledged=1 WHERE seq IN (SELECT seq {mailbox} AND seq<=?)",
                           (*mail_args, after))
            rows.extend(db.execute(
                f"""SELECT seq,'graph_message' AS event,NULL AS task_id,NULL AS child_id {mailbox}
                    AND seq>? AND expires_at>? ORDER BY seq LIMIT 101""",
                (*mail_args, max(self._inbox_baseline, after), self._clock()),
            ))
            rows.sort(key=lambda row: row["seq"])
        updates = [dict(row) | {"content": staged.events[row["seq"]].body
                                if staged and row["seq"] in staged.events else self._payload(row["seq"])}
                   for row in rows[:100]]
        for update in updates:
            if update["event"] == "task_message":
                db.execute("DELETE FROM message_wakes WHERE seq=? AND recipient=? AND taken IS NULL",
                           (update["seq"], session))
        return {"updates": updates, "next_after": updates[-1]["seq"] if updates else after, "has_more": len(rows) > 100}

    def read_task_updates(self, token, task_id, after=0):
        after = self._update_cursor(after)
        with self._transaction() as (db, staged):
            self._expire(db, staged)
            task = self._get_task(db, token, task_id)
            actor = self._session(db, token)
            result = self._read_updates(db, actor, task, after, acknowledge=True, staged=staged)
            return result | self.board.summary(db, actor) | self.board.dependencies(db, actor, task, changes_only=True)

    def wait_task_updates(self, token, upstream, after=0, progress="", board_refs=None):
        after = self._update_cursor(after)
        if not isinstance(progress, str) or len(progress) > 8000:
            raise ValueError("progress 必须是至多 8000 字符的文本")
        with self._transaction() as (db, staged):
            self._expire(db, staged)
            task = self._running_stage(db, token, upstream)
            result = self._read_updates(db, task["child_id"], task, after, acknowledge=True, staged=staged)
            self.board.configure_wait(db,task,board_refs)
            notices=self.board.task_notices(db,task,consume=True)
            if notices:
                result["board_updates"]=notices
            if result["updates"] or notices:
                return {"status": "updates_available", **result}
            db.execute("UPDATE agent_tasks SET status='waiting_subtask', expires_at=NULL, updates_after=? WHERE id=?",
                       (after, task["id"]))
            if progress.strip():
                self._notify(db, staged, task["child_id"], "update_checkpoint", task["id"],
                             {"update_checkpoint": progress.strip()})
            self._task_event(db, staged, task, "waiting_subtask")
            return {"status": "waiting_subtask"}

    def _decision_upstream(self, db, staged, token, task, upstream):
        link = db.execute("SELECT * FROM agent_subtasks WHERE task_id=?", (task["id"],)).fetchone()
        if link is None:
            if upstream is not None:
                raise SessionConflict("该任务未关联上级委托")
            return None
        outer = self._running_stage(db, token, upstream)
        if (outer["id"], outer["attempt"]) != (link["upstream_id"], link["upstream_attempt"]):
            raise SessionConflict("该子任务与当前委托不匹配")
        if not task["background"]:
            self._wait_for_subtask(db, staged, outer)
        return outer

    @staticmethod
    def _decision_receipt(db, outer, **receipt):
        if outer is not None:
            # Denying a synchronous extension can make the outer task resumable immediately.
            receipt["upstream_status"] = db.execute(
                "SELECT status FROM agent_tasks WHERE id=?", (outer["id"],)
            ).fetchone()[0]
        return receipt

    def _task_material(self, db, task):
        rows = db.execute(
            """SELECT seq,event FROM agent_session_events WHERE session_id=? AND task_id=?
               AND event IN ('dispatched','clarified','extension_approved','update_checkpoint') ORDER BY seq""",
            (task["child_id"], task["id"]),
        ).fetchall()
        material = {}
        for row in rows:
            if row["event"] == "clarified":
                material.pop("extension", None)
                material.pop("update_checkpoint", None)
            material.update(self._payload(row["seq"]) or {})
        if "instruction" not in material:
            raise SessionConflict("原任务正文已不可用，请重新委托")
        return material

    def _get_task(self, db, token, task_id, owner=None):
        session = self._session(db, token)
        task_id = _text(task_id, "task_id", limit=64)
        task = db.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        if isinstance(token, (PanelTreeRoot, PanelMember)) and not token.operator and self.board.task_run(db, task_id):
            raise PermissionError("请先解锁 Strict 协作黑板")
        participants = (owner,) if owner else ("parent_id", "child_id")
        if task is None or all(task[field] != session for field in participants):
            raise PermissionError("该任务不属于当前会话")
        return task

    def _result_task(self, db, token, task_id, attempt, stage=None):
        if type(attempt) is not int or attempt <= 0:
            raise ValueError("attempt 必须为正整数")
        task = self._get_task(db, token, task_id, "child_id")
        stage = 1 if stage is None else stage
        if type(stage) is not int or stage < 1:
            raise ValueError("stage 必须为正整数")
        if task["attempt"] != attempt or task["stage"] != stage:
            raise SessionConflict("任务未在这一尝试中运行")
        return task

    def _running_stage(self, db, token, upstream):
        if not isinstance(upstream, dict) or upstream.keys() != {"task_id", "attempt", "stage"}:
            raise ValueError("upstream 必须包含 task_id、attempt 和 stage")
        task = self._result_task(db, token, upstream["task_id"], upstream["attempt"], upstream["stage"])
        if task["status"] not in ("running", "overdue"):
            raise SessionConflict("只能在正在运行的阶段调用子任务")
        return task

    def request_extension(self, token, task_id, attempt, stage, requested_seconds, reason, progress=""):
        if type(requested_seconds) is not int or not 1 <= requested_seconds <= self._max_task_timeout:
            raise ValueError(f"申请秒数必须在 1 至 {int(self._max_task_timeout)} 之间")
        request = {"requested_seconds": requested_seconds, "reason": _text(reason, "reason", limit=2000),
                   "progress": _text(progress, "progress", required=False, limit=8000)}
        with self._transaction() as (db, staged):
            now = self._clock()
            self._expire(db, staged, now)
            task = self._result_task(db, token, task_id, attempt, stage)
            for field in ("reason", "progress"):
                request[field] = self.board.outbound_text(db, task, request[field])
            if task["status"] == "extension_requested" and task["expires_at"] > now:
                if self._task_view(db, task["parent_id"], task, False)["result"] == request:
                    return {"task_id": task_id, "status": "extension_requested"}
            if task["status"] not in ("running", "overdue"):
                raise SessionConflict("须在当前阶段仍在执行且未到硬截止时申请加时")
            db.execute("UPDATE agent_tasks SET status='extension_requested', expires_at=? WHERE id=?",
                       (min(now + self._queue_timeout, task["overall_deadline_at"] + task["grace_seconds"]), task_id))
            self._task_event(db, staged, task, "extension_requested", request)
            return {"task_id": task_id, "status": "extension_requested"}

    def decide_extension(self, token, task_id, event_seq, approved_seconds, *, total_extension_seconds=0, upstream=None):
        if type(event_seq) is not int or event_seq < 1:
            raise ValueError("请传入当前加时请求的 result_seq")
        for value in (approved_seconds, total_extension_seconds):
            if type(value) is not int or not 0 <= value <= self._max_task_timeout:
                raise ValueError(f"审批秒数必须在 0 至 {int(self._max_task_timeout)} 之间")
        if not approved_seconds and total_extension_seconds:
            raise ValueError("拒绝加时时，总预算增量应为 0")
        with self._transaction() as (db, staged):
            now = self._clock()
            self._expire(db, staged, now)
            self.board.guard(db, self._session(db, token))
            task = self._get_task(db, token, task_id, "parent_id")
            view = self._task_view(db, task["parent_id"], task, False)
            if (task["status"] != "extension_requested" or view["result_seq"] != event_seq
                    or task["expires_at"] <= now):
                raise SessionConflict("该加时请求已变更或超时")
            outer = self._decision_upstream(db, staged, token, task, upstream)
            outer_deadline = task["created_at"] + task["paused_seconds"] + self._max_task_timeout
            if outer is not None:
                outer_deadline = min(outer_deadline, outer["overall_deadline_at"])
            if not approved_seconds:
                db.execute("UPDATE agent_tasks SET status='extension_denied', expires_at=NULL WHERE id=?", (task_id,))
                self._task_event(db, staged, task, "extension_denied", {"reason": "父节点拒绝了加时申请",
                                                                        "progress": view["result"]["progress"]})
                return self._decision_receipt(db, outer, task_id=task_id, status="extension_denied")
            total_deadline = min(task["overall_deadline_at"] + total_extension_seconds, outer_deadline)
            if total_deadline <= now:
                raise SessionConflict("总预算已用完，请同时增加总时限，并确认上游预算充足")
            db.execute("""UPDATE agent_tasks SET status='resumable', alert_seq=NULL, expires_at=?, overall_deadline_at=?,
                          stage_timeout_seconds=? WHERE id=?""",
                       (min(now + self._queue_timeout, total_deadline), total_deadline, approved_seconds, task_id))
            self._task_event(db, staged, task, "extension_approved", {
                "extension": {"approved_seconds": approved_seconds, "progress": view["result"]["progress"]},
            })
            return self._decision_receipt(db, outer, task_id=task_id, status="resumable",
                                          overall_deadline_at=total_deadline)

    def _hold_result(self, db, staged, task, now):
        if task["status"] in ("running", "overdue"):
            db.execute("UPDATE agent_tasks SET status='buffered', expires_at=? WHERE id=?",
                       (now + self._queue_timeout, task["id"]))
            # The sender has finished this stage. Its dependencies must not keep either
            # side's inbox full while the last reply waits for a delivery slot.
            self._close_dependencies(db, staged, task)
        return {"task_id": task["id"], "status": "buffered", "signal": "busy"}

    def result_slot(self, token, task_id, attempt, stage=None):
        with self._transaction() as (db, staged):
            now = self._clock()
            self._expire(db, staged, now)
            task = self._result_task(db, token, task_id, attempt, stage)
            if task["status"] in ("running", "overdue", "buffered") and self._delivery_blocked(db, task):
                return self._hold_result(db, staged, task, now)
            return {"task_id": task["id"], "status": task["status"], "signal": "ready"}

    @staticmethod
    def _host_retries(db, child):
        # The receiving mailbox is shared across all native senders.
        return db.execute(
            """SELECT 1 FROM codex_tree_sessions WHERE session_id=?
               UNION ALL SELECT 1 FROM agent_session_runtime WHERE session_id=?
               AND backend IN ('codex','deepseek-harness','opencode')""",
            (child, child),
        ).fetchone() is not None

    @staticmethod
    def _result_payload(status, content):
        if status in ("needs_clarification", "clarification_limit"):
            return {"question": content}
        if status == "declined":
            return {"reason": content}
        return {"output": content}

    def _accept_result(self, db, staged, task, status, content, now, digest=None):
        deadline = now + self._queue_timeout if status == "needs_clarification" else None
        # Compare retries against the submitted text, even if two replies
        # would look identical after redaction. Recheck references at delivery.
        digest = digest or _digest(content)
        content = self.board.outbound_text(db, task, content)
        db.execute("UPDATE agent_tasks SET status=?, expires_at=?,result_digest=? WHERE id=?",
                   (status, deadline, digest, task["id"]))
        self._task_event(db, staged, task, status, self._result_payload(status, content))
        return {"task_id": task["id"], "status": status}

    def _flush_result_outbox(self, db, staged):
        # No scan of other recipients. Expiry and dependent cancellations may
        # release more slots, so drain the work set until it is empty.
        if not any(receiver in self._result_outbox for receiver in staged.released):
            staged.released.clear()
            return
        now = self._clock()
        self._expire(db, staged, now)
        while staged.released:
            receiver = staged.released.pop()
            queue = self._result_outbox.get(receiver)
            if not queue:
                continue
            flow = self._inbox_flow(db, receiver)
            slots = flow["capacity"] - flow["unread"]
            for key, (status, content) in queue.items():
                if slots <= 0:
                    break
                if key in staged.discard:
                    continue
                task = db.execute(
                    """SELECT * FROM agent_tasks WHERE id=? AND attempt=? AND stage=?
                       AND parent_id=? AND status='buffered'""", (*key, receiver)
                ).fetchone()
                if task is None:
                    staged.discard[key] = receiver
                    continue
                self._accept_result(db, staged, task, status, content, now, task["result_digest"])
                slots -= 1

    def native_turn_ended(self, token, task_id, attempt, stage, outcome):
        """Handle a verified Codex turn failure, without replaying its work."""
        if outcome not in ("interrupted", "failed"):
            raise ValueError("原生回合未确认中断或失败")
        with self._transaction() as (db, staged):
            now = self._clock()
            self._expire(db, staged, now)
            task = self._result_task(db, token, task_id, attempt, stage)
            if task["status"] not in ("running", "overdue"):
                return
            if task["workspace_access"] != "read" or db.execute(
                    "SELECT 1 FROM agent_subtasks WHERE upstream_id=? AND upstream_attempt=?",
                    (task_id, attempt)).fetchone():
                self._pause(db, staged, task, "native_turn_" + outcome)
                return
            content = f"Codex 原生回合已结束（{outcome}），未提交结果。"
            if self._delivery_blocked(db, task):
                self._hold_result(db, staged, task, now)
                staged.enqueue[(task_id, attempt, stage)] = (task["parent_id"], ("failed", content))
            else:
                self._accept_result(db, staged, task, "failed", content, now)

    def result(self, token, task_id, attempt, status, content, *, stage=None):
        if status not in ("completed", "failed", "declined", "needs_clarification"):
            raise ValueError("未知的任务结果状态")
        content = _text(content, "content", limit=16000)
        with self._transaction() as (db, staged):
            now = self._clock()
            self._expire(db, staged, now)
            task = self._result_task(db, token, task_id, attempt, stage)
            if task["status"] in ("overall_timeout", "timeout", "delivery_timeout"):
                return {"task_id": task_id, "status": task["status"]}
            if status == "needs_clarification" and attempt >= 2:
                status = "clarification_limit"
            if task["status"] in ("running", "overdue", "buffered"):
                if status == "completed" and task["status"] != "buffered":
                    db.execute("DELETE FROM agent_quota_probes WHERE session_id=? AND phase='trial'",
                               (task["child_id"],))
                key = (task_id, attempt, task["stage"])
                receiver = task["parent_id"]
                pending = self._result_outbox.get(receiver, {}).get(key)
                if pending is not None and (pending[0] != status or
                        (task["result_digest"] or _digest(pending[1])) != _digest(content)):
                    raise SessionConflict("本阶段已暂存其他回包，不能覆盖")
                if self._delivery_blocked(db, task):
                    receipt = self._hold_result(db, staged, task, now)
                    if self._host_retries(db, task["child_id"]):
                        if pending is None:
                            safe = self.board.outbound_text(db, task, content)
                            db.execute("UPDATE agent_tasks SET result_digest=? WHERE id=?", (_digest(content), task_id))
                            staged.enqueue[key] = (receiver, (status, safe))
                        receipt["auto_retry"] = True
                    return receipt
                return self._accept_result(db, staged, task, status, content, now)
            # _result_task already checked sender, attempt and stage. Never create a second event.
            if task["status"] == status and task["result_digest"] == _digest(content):
                return {"task_id": task_id, "status": status}
        # Commit any ancestor expiry and dependent cancellations before reporting the conflict.
        raise SessionConflict("任务未在这一尝试中运行")

    def clarify(self, token, task_id, context, *, upstream=None, event_seq=None):
        context = _text(context, "context")
        if event_seq is not None and (type(event_seq) is not int or not 0 < event_seq <= 2**63 - 1):
            raise ValueError("event_seq 必须是有效的澄清事件序号")
        with self._transaction() as (db, staged):
            self.board.guard(db, self._session(db, token))
            task = self._get_task(db, token, task_id, "parent_id")
            if task["status"] != "needs_clarification":
                raise SessionConflict("任务当前未等待澄清")
            now = self._clock()
            self._expire(db, staged, now)
            task = self._get_task(db, token, task_id, "parent_id")
            if task["status"] != "needs_clarification":
                return {"task_id": task_id, "status": task["status"]}
            outer = self._decision_upstream(db, staged, token, task, upstream)
            question = self._task_view(db, task["parent_id"], task, True, staged)
            if event_seq is not None and event_seq != question["result_seq"]:
                raise SessionConflict("指定的澄清事件已经失效")
            db.execute("UPDATE agent_tasks SET status='queued', expires_at=?, updates_after=NULL WHERE id=?",
                       (now + self._queue_timeout, task_id))
            self._task_event(db, staged, task, "clarified", {"clarification": context})
            return self._decision_receipt(db, outer, task_id=task_id, status="queued")
