"""Peer discovery, task dependency checks and per-recipient mailboxes for live sessions."""

import json
from uuid import uuid4

from .session_protocol import ACTIVE_STATUSES, DispatchRequestConflict, SessionConflict, TopologyChanged, _digest, _text


MAX_TOPIC_TASKS = 64
MAX_TOPIC_POSTS = 128


class SessionGraph:
    def __init__(self, exchange):
        self.exchange = exchange

    def _membership(self, db, token):
        session = self.exchange._session(db, token)
        group = self.exchange._session_tree(db, session)
        if not group or not group["graph_id"]:
            raise PermissionError("当前会话尚未加入 Graph 或 Hybrid 协作组")
        return session, group

    def describe(self, token):
        host = self.exchange
        with host._transaction() as (db, staged):
            session, group = self._membership(db, token)
            host._expire(db, staged)
            graph = host._tree_view(db, group["root_id"])
            peers = []
            for row in db.execute(
                """SELECT b.id AS binding_id, s.id AS session_id, s.label, r.backend, r.model_name, r.native_title,
                          p.body, p.published_at, c.knowledge_bases, w.session_id AS known_worker,
                          (SELECT count(*) FROM agent_tasks WHERE child_id=s.id
                           AND status IN ('queued','resumable')) AS queued,
                          EXISTS(SELECT 1 FROM agent_tasks WHERE child_id=s.id
                                 AND status IN ('running','overdue','buffered')) AS busy
                   FROM agent_bindings b JOIN agent_sessions s ON s.id=b.child_id
                   LEFT JOIN agent_session_runtime r ON r.session_id=s.id
                   LEFT JOIN agent_session_profiles p ON p.session_id=s.id
                   LEFT JOIN agent_session_capabilities c ON c.session_id=s.id
                   LEFT JOIN agent_session_workers w ON w.session_id=s.id
                   WHERE b.graph_id=? AND b.parent_id=? AND b.active=1 ORDER BY s.label,s.id""",
                (group["graph_id"], session),
            ):
                peers.append({key: row[key] for key in ("session_id", "label", "native_title", "binding_id", "queued")}
                             | {"busy": bool(row["busy"])} | host._profile_view(db, row, row["session_id"]))
            if policy := host.board.for_member(db, session):
                for peer in peers:
                    peer["access"] = host.board.access(db, policy, session, peer["session_id"])
                    peer["can_delegate"] = host.board.may_delegate(db, session, peer["session_id"], group["graph_id"])
            relations = {}
            if graph["topology"] == "hybrid":
                children = {link["child_id"] for link in graph["links"] if link["parent_id"] == session}
                parent = next((link["parent_id"] for link in graph["links"] if link["child_id"] == session), None)
                for peer in peers:
                    peer["relation"] = "child" if peer["session_id"] in children else "peer"
                relations = {"links": graph["links"], "parent_id": parent,
                             "children": [peer for peer in peers if peer["relation"] == "child"],
                             "message_only": [parent] if parent else []}
            tasks = db.execute(
                """SELECT t.id AS task_id, t.topic_id, t.parent_id AS requester_id, t.child_id AS executor_id,
                          t.status, t.attempt, t.stage, t.overall_deadline_at, t.alert_seq,
                          t.overall_deadline_at+t.grace_seconds AS hard_deadline_at, i.batch_id
                   FROM agent_tasks t JOIN agent_bindings b ON b.id=t.binding_id
                   LEFT JOIN agent_batch_items i ON i.task_id=t.id
                   WHERE b.graph_id=? AND (t.parent_id=? OR t.child_id=?)
                   ORDER BY t.created_at DESC, t.rowid DESC LIMIT 32""",
                (group["graph_id"], session, session),
            ).fetchall()
            return {
                **host._own_role(db, session),
                **relations, "topology": graph["topology"], "graph_id": group["graph_id"], "session_id": session,
                "revision": group["revision"], "template": graph["template"], "edges": graph["edges"],
                "members": graph["members"], "peers": peers, "can_manage_graph": group["manager_id"] == session and not policy,
                **host.board.summary(db, session),
                "presence": host._presence(db, session),
                "paused_tasks": host._paused_tasks(db, session),
                "result_inbox": host._inbox_flow(db, session),
                "query_context": host._query_context(db, session, group["graph_id"]),
                "recent_tasks": [dict(row) for row in tasks],
                "unread_messages": self._unread(db, group["graph_id"], session),
            }

    def request(self, token, tasks, graph_id, revision, request_id, upstream=None, dispatch_policy="atomic"):
        graph_id = _text(graph_id, "graph_id", limit=64)
        if type(revision) is not int or revision < 1:
            raise ValueError("请提供当前图版本 revision")
        if not isinstance(tasks, list) or not 1 <= len(tasks) <= 31:
            raise ValueError("一次请求需要 1 至 31 个邻居")
        prepared = []
        for task in tasks:
            if not isinstance(task, dict) or "peer_id" not in task or "child_id" in task:
                raise ValueError("每项协作请求都要指定 peer_id")
            fields = dict(task)
            fields["child_id"] = fields.pop("peer_id")
            prepared.append(fields)
        return self.exchange._dispatch_tasks(
            token, prepared, upstream, revision, _text(request_id, "request_id", limit=64),
            background=True, graph_id=graph_id, dispatch_policy=dispatch_policy,
        )

    def check_dependencies(self, db, sender, recipients, outer, graph_id):
        if outer is None:
            if db.execute("""SELECT 1 FROM agent_tasks WHERE child_id=? AND status IN ('running','overdue')
                             AND topic_id IS NOT NULL""", (sender,)).fetchone():
                raise SessionConflict("处理协作请求期间，继续分工须携带当前 upstream 阶段")
        else:
            if not outer["topic_id"] or not db.execute(
                "SELECT 1 FROM agent_bindings WHERE id=? AND graph_id=?", (outer["binding_id"], graph_id),
            ).fetchone():
                raise SessionConflict("只能在同一 Graph 内继续分工")
            # Check *all* active branches of this topic, including parallel siblings.
            # Separate topics and ordinary conversations are free to travel in both directions.
            incoming = {}
            for row in db.execute(
                f"SELECT parent_id,child_id FROM agent_tasks WHERE topic_id=? AND status IN {ACTIVE_STATUSES}",
                (outer["topic_id"],),
            ):
                incoming.setdefault(row["child_id"], []).append(row["parent_id"])
            paths = {sender: [sender]}
            pending = [sender]
            while pending:
                node = pending.pop()
                if node in recipients:
                    cycle = " → ".join([sender, *paths[node]])
                    raise SessionConflict(f"协作请求会形成循环依赖 {cycle}，请改用消息")
                for parent in incoming.get(node, ()):
                    if parent not in paths:
                        paths[parent] = [parent, *paths[node]]
                        pending.append(parent)
            count = db.execute("SELECT count(*) FROM agent_tasks WHERE topic_id=?", (outer["topic_id"],)).fetchone()[0]
            if count + len(recipients) > MAX_TOPIC_TASKS:
                raise SessionConflict("该主题已达协作请求上限，请汇总现有进展")
        for recipient in recipients:
            count = db.execute("""SELECT count(*) FROM agent_tasks WHERE child_id=?
                                  AND status IN ('queued','resumable')""", (recipient,)).fetchone()[0]
            if count >= self.exchange._inbox_capacity:
                raise SessionConflict("接收方任务队列已满，请稍后使用相同 request_id 重试")

    def _unread(self, db, graph_id, recipient):
        return db.execute(
            """SELECT count(*) FROM agent_graph_messages WHERE graph_id=? AND recipient_id=?
               AND acknowledged=0 AND expires_at>? AND seq>?""",
            (graph_id, recipient, self.exchange._clock(), self.exchange._inbox_baseline),
        ).fetchone()[0]

    def send(self, token, graph_id, revision, request_id, text, *, peer_id=None, broadcast=False, topic_id=None):
        graph_id = _text(graph_id, "graph_id", limit=64)
        request_id = _text(request_id, "request_id", limit=64)
        text = _text(text, "text", limit=8000)
        if type(revision) is not int or revision < 1:
            raise ValueError("请提供当前图版本 revision")
        if topic_id is not None:
            topic_id = _text(topic_id, "topic_id", limit=64)
        if type(broadcast) is not bool or broadcast == (peer_id is not None):
            raise ValueError("请指定一个 peer_id 或明确选择广播")
        if not broadcast:
            peer_id = _text(peer_id, "peer_id", limit=64)
        fingerprint = _digest(json.dumps(["graph_message", graph_id, revision, peer_id, text, topic_id]))
        host = self.exchange
        with host._transaction() as (db, staged):
            sender, group = self._membership(db, token)
            host.board.guard(db, sender)
            if graph_id != group["graph_id"]:
                raise TopologyChanged("协作组已切换，请重新读取 Graph")
            previous = db.execute(
                "SELECT fingerprint,response FROM agent_dispatch_requests WHERE parent_id=? AND request_id=?",
                (sender, request_id),
            ).fetchone()
            if previous:
                if previous["fingerprint"] != fingerprint:
                    raise DispatchRequestConflict("同一个 request_id 已用于不同的请求")
                receipt = json.loads(previous["response"])
                states = {row["recipient_id"]: (
                    "acknowledged" if row["acknowledged"] else
                    "expired" if row["seq"] <= host._inbox_baseline or row["expires_at"] <= host._clock()
                    else "queued"
                ) for row in db.execute(
                    "SELECT * FROM agent_graph_messages WHERE graph_id=? AND message_id=?",
                    (graph_id, receipt["message_id"]),
                )}
                unique = set(states.values()) or {"expired"}
                if unique != {"queued"}:
                    receipt["delivery"] = states
                    receipt["status"] = next(iter(unique)) if len(unique) == 1 else "mixed"
                return receipt
            if revision != group["revision"]:
                raise TopologyChanged("图结构已变更，请重新检查消息接收者")
            host._expire(db, staged)
            peers = [row[0] for row in db.execute(
                """SELECT child_id FROM agent_bindings WHERE graph_id=? AND parent_id=? AND active=1
                   UNION SELECT parent_id FROM agent_bindings WHERE graph_id=? AND child_id=? AND active=1
                   ORDER BY 1""", (graph_id, sender, graph_id, sender),
            )]
            if not peers or (not broadcast and peer_id not in peers):
                raise PermissionError("只能发送给当前图中的直连邻居")
            if broadcast and host.board.active(db, group["root_id"]):
                raise PermissionError("Strict 限制群发，请申请 L2 讨论区或提交 L4 公告提案")
            recipients = peers if broadcast else [peer_id]
            if any(self._unread(db, graph_id, target) >= host._inbox_capacity for target in recipients):
                raise SessionConflict("接收方消息队列已满，本次消息未发送。请稍后按原 request_id 重试")
            if topic_id:
                count = db.execute(
                    "SELECT count(DISTINCT message_id) FROM agent_graph_messages WHERE graph_id=? AND topic_id=?",
                    (graph_id, topic_id),
                ).fetchone()[0]
                if count >= MAX_TOPIC_POSTS:
                    raise SessionConflict("该主题已达到消息上限，请汇总讨论结果")
            message_id = uuid4().hex
            topic_id = topic_id or message_id
            payload = {"message_id": message_id, "topic_id": topic_id, "from_session_id": sender,
                       "text": text, "broadcast": broadcast}
            for recipient in recipients:
                seq = host._notify(db, staged, recipient, "graph_message", content=payload)
                db.execute(
                    """INSERT INTO agent_graph_messages
                       (seq,graph_id,message_id,topic_id,sender_id,recipient_id,expires_at) VALUES (?,?,?,?,?,?,?)""",
                    (seq, graph_id, message_id, topic_id, sender, recipient, host._clock() + host._unread_payload_ttl),
                )
                host._new_mail(db, recipient, seq, graph_id, sender)
                db.execute(
                    """UPDATE agent_tasks SET status='resumable', expires_at=?
                       WHERE child_id=? AND topic_id=? AND status='waiting_subtask' AND updates_after<?
                         AND binding_id IN (SELECT id FROM agent_bindings WHERE graph_id=?)""",
                    (host._clock() + host._queue_timeout, recipient, topic_id, seq, graph_id),
                )
            reply = {"status": "queued", "message_id": message_id, "topic_id": topic_id,
                     "recipients": recipients, "request_id": request_id}
            db.execute("INSERT INTO agent_dispatch_requests VALUES (?,?,?,?)",
                       (sender, request_id, fingerprint, json.dumps(reply)))
            return reply

    def read_messages(self, token, after=0):
        """Passing the last processed sequence releases that recipient's earlier mailbox slots."""
        host = self.exchange
        after = host._update_cursor(after)
        with host._transaction() as (db, _):
            session, group = self._membership(db, token)
            if after:
                if not db.execute(
                    "SELECT 1 FROM agent_graph_messages WHERE graph_id=? AND recipient_id=? AND seq=?",
                    (group["graph_id"], session, after),
                ).fetchone():
                    raise ValueError("after 须为本会话在当前图收到的消息序号")
                db.execute("""UPDATE agent_graph_messages SET acknowledged=1
                              WHERE graph_id=? AND recipient_id=? AND seq<=?""", (group["graph_id"], session, after))
            rows = db.execute(
                """SELECT seq FROM agent_graph_messages WHERE graph_id=? AND recipient_id=? AND acknowledged=0
                   AND seq>? AND expires_at>? ORDER BY seq LIMIT 101""",
                (group["graph_id"], session, host._inbox_baseline, host._clock()),
            ).fetchall()
            messages = [{"seq": row["seq"], **host._payload(row["seq"])} for row in rows[:100]]
            return {"messages": messages, "next_after": messages[-1]["seq"] if messages else after,
                    "has_more": len(rows) > 100}
