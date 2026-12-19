import sqlite3
from contextlib import contextmanager
import uuid
from datetime import datetime, timezone
from pathlib import Path

from agentlink.tree import NeedsClarification, StageTimeout, create_question_tree

from .config import (session_hard_grace, session_inbox_capacity, session_max_task_timeout, session_payload_retention,
                     session_task_timeout, tree_stage_timeout)
from .question_graph import QuestionGraph
from .sessions import SessionExchange

# Address rules for the legacy manual message endpoint.
RULES = {"main": {"researcher", "analyst", "reviewer"}, "researcher": {"main", "analyst"},
         "analyst": {"main", "researcher", "reviewer"}, "reviewer": {"main", "analyst"}}


def now():
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS conversations (
              id TEXT PRIMARY KEY, question TEXT NOT NULL, status TEXT NOT NULL,
              answer TEXT, error TEXT, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS messages (
              id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id),
              sender TEXT NOT NULL, recipient TEXT NOT NULL, kind TEXT NOT NULL,
              content TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, created_at);
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, question):
        conversation_id = str(uuid.uuid4())
        with self.connect() as db:
            db.execute("INSERT INTO conversations VALUES (?, ?, 'running', NULL, NULL, ?)",
                       (conversation_id, question, now()))
        return conversation_id

    def finish(self, conversation_id, status, answer=None, error=None):
        with self.connect() as db:
            db.execute("UPDATE conversations SET status=?, answer=?, error=? WHERE id=?",
                       (status, answer, error, conversation_id))

    def fail_interrupted_conversations(self):
        with self.connect() as db:
            db.execute("UPDATE conversations SET status='failed', error=? WHERE status='running'",
                       ("服务已重启，请重新提交问题。",))

    def send(self, conversation_id, sender, recipient, kind, content):
        if recipient not in RULES.get(sender, set()):
            raise PermissionError(f"communication not allowed: {sender} -> {recipient}")
        message = {"id": str(uuid.uuid4()), "conversation_id": conversation_id,
                   "sender": sender, "recipient": recipient, "kind": kind,
                   "content": content, "created_at": now()}
        with self.connect() as db:
            db.execute("INSERT INTO messages VALUES (:id, :conversation_id, :sender, :recipient, :kind, :content, :created_at)", message)
        return message

    def conversation(self, conversation_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
        return dict(row) if row else None

    def messages(self, conversation_id):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM messages WHERE conversation_id=? ORDER BY rowid", (conversation_id,)).fetchall()
        return [dict(row) for row in rows]


class Harness:
    def __init__(self, store, model, mode="single", communication_topology="tree"):
        if mode not in ("single", "multi"):
            raise ValueError("AGENT_MODE must be single or multi")
        if communication_topology not in ("tree", "graph"):
            raise ValueError("AGENT_COMMUNICATION_TOPOLOGY must be tree or graph")
        self.store = store
        self.model = model
        self.mode = mode
        self.communication_topology = communication_topology
        skill_tool_callback = getattr(model, "answer_with_skill_tool", None)
        if not getattr(model, "supports_skill_tools", True):
            skill_tool_callback = None
        stage_timeout = tree_stage_timeout()
        self.graph = QuestionGraph(model.answer, stage_timeout)
        self.tree = create_question_tree(
            model.answer, generate_with_skill_tool=skill_tool_callback,
            stage_timeout=stage_timeout,
        )
        self.sessions = SessionExchange(store.connect, stage_timeout=stage_timeout,
                                        inbox_capacity=session_inbox_capacity(), task_timeout=session_task_timeout(),
                                        max_task_timeout=session_max_task_timeout(),
                                        hard_grace=session_hard_grace(),
                                        **session_payload_retention())

    def ask(self, question, selected_agents=None):
        if selected_agents is not None:
            if self.mode == "single":
                raise ValueError("单 agent 模式不接受 agents")
            raise ValueError("多 agent 模式由服务端配置成员，不接受 agents")
        conversation_id = self.store.create(question)
        try:
            if self.mode == "single":
                answer = self.model.answer("你是主助手，请直接回答用户的问题。", question)
            elif self.communication_topology == "graph":
                answer = self.graph.run(question)
            else:
                answer = self.tree.run(question)
            self.store.finish(conversation_id, "completed", answer=answer)
        except NeedsClarification as exc:
            self.store.finish(conversation_id, "needs_clarification", answer=exc.question)
            return {
                "conversation_id": conversation_id, "status": "needs_clarification",
                "answer": exc.question, "agent_results": {},
            }
        except StageTimeout as exc:
            self.store.finish(conversation_id, "timeout", error=str(exc))
            return {
                "conversation_id": conversation_id, "status": "timeout", "error": str(exc),
                "agent_id": exc.agent_id, "stage_index": exc.stage_index,
            }
        except Exception:
            self.store.finish(conversation_id, "failed", error="任务执行失败，请检查模型配置及服务日志。")
            raise
        return {"conversation_id": conversation_id, "answer": answer, "agent_results": {}}

    def close(self):
        self.graph.close()
        self.tree.close()

