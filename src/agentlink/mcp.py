"""Local stdio MCP tools for the existing Agent Harness."""
import argparse
import math
import os
import sqlite3
from contextlib import closing, nullcontext
from typing import Annotated, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context as ToolContext
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from agentlink.host.config import HOME, database, load_env
from agentlink.sessions.client import DispatchOutcomeUnknown, SessionClient, SessionRequestError
from agentlink.sessions.credentials import load_credentials
from agentlink.sessions.runtime import WorkerPresence


NodeId = Annotated[str, Field(min_length=1, max_length=64)]
Instruction = Annotated[str, Field(min_length=1, max_length=10000)]
Context = Annotated[str, Field(max_length=10000)]
Files = Annotated[list[Annotated[str, Field(min_length=1, max_length=512)]],
                  Field(max_length=64, description="相对执行者工作目录的文件路径。省略两份清单时按整个目录调度。")]


class TreeLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parent_id: NodeId
    child_id: NodeId


class TaskStage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: NodeId
    attempt: Annotated[int, Field(ge=1)]
    stage: Annotated[int, Field(ge=1)]


class DelegationTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    child_id: NodeId
    workspace_access: Literal["read", "write"] = "write"
    delivery_policy: Literal["private","inherit_on_takeover","share_upstream"] = "inherit_on_takeover"
    read_files: Files | None = None
    write_files: Files | None = None
    instruction: Instruction
    context: Context = ""
    binding_id: NodeId | None = None
    stage_timeout_seconds: Annotated[int, Field(ge=1, description="本子任务每阶段的执行预算，受总时限约束")] | None = None
    task_timeout_seconds: Annotated[int, Field(ge=1, description="本子任务从派发起的总预算，受上级和宿主上限约束")] | None = None


class RoutedTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_id: NodeId
    instruction: Instruction
    binding_id: NodeId | None = None
    context: Context = ""
    workspace_access: Literal["read","write"] = "read"
    delivery_policy: Literal["private","inherit_on_takeover","share_upstream"] = "inherit_on_takeover"
    read_files: Files | None = None
    write_files: Files | None = None
    stage_timeout_seconds: Annotated[int, Field(ge=1)] | None = None
    task_timeout_seconds: Annotated[int, Field(ge=1)] | None = None


class GraphEdge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: NodeId
    target_id: NodeId


class PeerTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    peer_id: NodeId
    workspace_access: Literal["read", "write"] = "write"
    delivery_policy: Literal["private","inherit_on_takeover","share_upstream"] = "inherit_on_takeover"
    read_files: Files | None = None
    write_files: Files | None = None
    instruction: Instruction
    context: Context = ""
    binding_id: NodeId | None = None
    stage_timeout_seconds: Annotated[int, Field(ge=1)] | None = None
    task_timeout_seconds: Annotated[int, Field(ge=1)] | None = None


def _session_request(client, endpoint, data=None, *, timeout=10, dispatch=False):
    try:
        if dispatch:
            return client.dispatch(endpoint, data)
        return client.request(endpoint, data, timeout=timeout)
    except SessionRequestError as exc:
        code = exc.payload.get("code") if isinstance(exc.payload, dict) else None
        label = f"HTTP {exc.status} ({code})" if code else f"HTTP {exc.status}"
        raise ToolError(f"{label}，{exc}") from exc
    except DispatchOutcomeUnknown as exc:
        raise ToolError(str(exc)) from exc
    except OSError as exc:
        if data is None:
            raise ToolError("无法读取本机协作服务，请检查服务和端口。") from exc
        raise ToolError("连接中断或超时，写入结果未知。请先查询状态。") from exc
    except ValueError as exc:
        raise ToolError("本机协作服务返回了无效 JSON。") from exc


def _run_question(client, question, timeout, topology):
    try:
        health = client.request_harness("/health", timeout=5)
    except (OSError, ValueError, SessionRequestError) as exc:
        raise ToolError("无法读取本机协作服务状态，请检查服务和端口。") from exc
    if not (
        health.get("status") == "ok" and health.get("agent_mode") == "multi"
        and health.get("configured_communication_topology") == topology
        and health.get("communication_topology_implemented") is True
    ):
        raise ToolError(f"请在宿主启用 AGENT_MODE=multi 和 AGENT_COMMUNICATION_TOPOLOGY={topology}。")
    try:
        payload = client.request_harness("/ask", {"question": question}, timeout=timeout)
    except SessionRequestError as exc:
        if exc.status == 504 and isinstance(exc.payload, dict) and exc.payload.get("status") == "timeout":
            payload = exc.payload
        else:
            raise ToolError(f"HTTP {exc.status}，{exc}") from exc
    except (OSError, ValueError) as exc:
        raise ToolError("已发出问答请求，结果未知。服务可能仍在执行，请避免重复提交。") from exc
    return {"status": "completed", **payload, "model_backend": health["model_backend"]}


def _desktop_session(port, database, ctx, *, returning=None):
    from .host.instances import registry, directory, live_port
    from .host.config import database as default_database
    if port or database.resolve() != default_database().resolve():
        return _single_desktop(port, database, ctx, returning=returning)
    matches = []
    for name in ("release", *registry()):
        path = database if name == "release" else directory(name)/"data/harness.db"
        if not path.exists():
            continue
        try:
            client = _single_desktop(None, path, ctx, returning=returning)
        except _NotBound:
            continue
        active = live_port(name)
        if active:
            matches.append(_single_desktop(active, path, ctx, returning=returning))
    if len(matches) != 1:
        raise ToolError("请确认当前对话已在唯一在线实例中绑定，避免跨实例复用同一原生会话")
    return matches[0]


class _NotBound(ToolError):
    pass


def _single_desktop(port, database, ctx, *, returning=None):
    # Codex supplies threadId in stdio metadata, outside model tool arguments.
    thread = (ctx.request_context.meta or {}).get("threadId")
    if not isinstance(thread, str) or not thread or len(thread) > 128:
        raise ToolError("Codex 没有提供当前线程身份，请从已绑定的桌面对话调用此工具。")
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            row = db.execute(
                """SELECT s.token FROM codex_tree_sessions s
                   JOIN agent_session_tree_members m ON m.session_id=s.session_id
                   JOIN codex_tree_groups g ON g.root_id=m.root_id
                   WHERE s.thread_id=? AND CASE WHEN s.session_id=g.root_id THEN g.desktop_root
                                                ELSE g.desktop_children END=1""", (thread,),
            ).fetchone()
            if row is None and returning is not None:
                row = db.execute(
                    """SELECT s.token FROM codex_tree_sessions s JOIN agent_tasks t ON t.child_id=s.session_id
                       WHERE s.thread_id=? AND t.id=? AND t.attempt=? AND t.stage=?
                         AND t.status IN ('running','overdue','buffered')""",
                    (thread, returning.task_id, returning.attempt, returning.stage),
                ).fetchone()
    except sqlite3.Error as exc:
        raise ToolError("无法读取桌面协作绑定，请启动新版 Tree 服务并检查数据库配置。") from exc
    if row is None:
        raise _NotBound("当前对话未以桌面模式加入协作组。请在面板核对绑定和 Codex 运行位置。")
    return SessionClient(port, row[0])


def make_mcp_server(port, *, session_token="", run_timeout=240, harness="python", desktop_database=None):
    if harness not in ("python", "codex"):
        raise ValueError("harness 必须是 python 或 codex")
    if harness == "codex" and not session_token and desktop_database is None:
        raise ValueError("Codex 模式的 MCP 用于已有会话，请提供 --session 或 AGENT_MCP_SESSION_TOKEN")
    mcp = MCPServer("agent-collaboration")
    client = SessionClient(port, session_token)

    def caller(ctx):
        return client if desktop_database is None else _desktop_session(port, desktop_database, ctx)

    def request(ctx, endpoint, data=None, *, dispatch=False):
        return _session_request(caller(ctx), endpoint, data, dispatch=dispatch)

    if harness == "python":
        @mcp.tool(structured_output=True)
        def run_tree(question: Instruction) -> dict[str, object]:
            """在 Python Harness 运行预配置的多 Agent Tree，等待最终答案或澄清请求。"""
            return _run_question(client, question, run_timeout, "tree")

        @mcp.tool(structured_output=True)
        def run_graph(question: Instruction) -> dict[str, object]:
            """在 Python Harness 运行预配置的三成员 Graph 问答，独立于已绑定的桌面会话。"""
            return _run_question(client, question, run_timeout, "graph")

    if not session_token and desktop_database is None:
        return mcp

    if desktop_database is None:
        snapshot = _session_request(client, "/inbox")
        can_manage_tree = snapshot["can_manage_tree"]
        _session_request(client, "/flow", {})
    else:
        can_manage_tree = True

    @mcp.tool(structured_output=True, annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    def get_collaboration_context(ctx: ToolContext) -> dict[str, object]:
        """协作入口。查看本会话职责、可直连目标、委派方向、当前阶段和权限。"""
        return request(ctx, "/collaboration-context", {})

    @mcp.tool(structured_output=True)
    def dispatch_task(ctx: ToolContext, revision: int, request_id: NodeId, tasks: list[RoutedTask],
                      graph_id: NodeId | None = None, upstream: TaskStage | None = None,
                      dispatch_policy: Literal["atomic","best_effort","wait_available"]="atomic") -> dict[str,object]:
        """按上下文的 revision 和 graph_id 向 target_id 正式派单。执行中带 upstream。默认只读。"""
        return request(ctx,"/dispatch-task",dict(revision=revision,graph_id=graph_id,request_id=request_id,
            tasks=[t.model_dump(exclude_none=True) for t in tasks],dispatch_policy=dispatch_policy,
            upstream=upstream.model_dump() if upstream else None),dispatch=True)

    @mcp.tool(structured_output=True, annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    def get_tree(ctx: ToolContext) -> dict[str, object]:
        """改树或派发前查看拓扑、直属节点的能力来源、负载和 query_context。核对近期任务，避免重复派发。"""
        current_client = caller(ctx)
        tree = _session_request(current_client, "/tree")
        current = _session_request(current_client, "/inbox")
        if current.get("topology") in ("graph", "hybrid"):
            return {"tree": None, "topology": current["topology"], "session_id": current["session_id"],
                    "hint": "请使用 get_graph 读取当前 Graph 或 Hybrid 的连接。"}
        return {"tree": tree, **{key: current[key] for key in
                ("session_id", "parent_id", "children", "topology_revision", "has_queued_work", "query_context",
                 "presence", "paused_tasks")}}

    @mcp.tool(structured_output=True, annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    def get_graph(ctx: ToolContext) -> dict[str, object]:
        """查询 Graph 或 Hybrid、可派单邻居 peers、能力、负载和消息数。派发前查 query_context 的近期查询和成本提示。"""
        return request(ctx, "/graph")

    @mcp.tool(structured_output=True)
    def request_collaboration(
        ctx: ToolContext, graph_id: NodeId, revision: Annotated[int, Field(ge=1)],
        tasks: Annotated[list[PeerTask], Field(min_length=1, max_length=31)],
        request_id: NodeId, upstream: TaskStage | None = None,
        dispatch_policy: Literal["atomic","best_effort","wait_available"] = "atomic",
    ) -> dict[str, object]:
        """Graph 或 Hybrid 向 peers 中的平级节点或直属下级派单。每人一项，执行请求期间带上 upstream。重试使用原 request_id。"""
        return request(ctx, "/graph/request", {
            "graph_id": graph_id, "revision": revision, "dispatch_policy":dispatch_policy, "tasks": [task.model_dump() for task in tasks],
            "request_id": request_id, "upstream": upstream.model_dump() if upstream else None,
        }, dispatch=True)

    @mcp.tool(structured_output=True)
    def send_peer_message(ctx: ToolContext, graph_id: NodeId, revision: Annotated[int, Field(ge=1)],
                          peer_id: NodeId, text: Annotated[str, Field(min_length=1, max_length=8000)],
                          request_id: NodeId, topic_id: NodeId | None = None) -> dict[str, object]:
        """Graph 给一个直连邻居发消息。相关讨论沿用 topic_id，消息进入收件箱。要主动启动工作用 request_collaboration。"""
        return request(ctx, "/graph/send", {"graph_id": graph_id, "revision": revision, "peer_id": peer_id,
                                           "request_id": request_id, "text": text, "topic_id": topic_id}, dispatch=True)

    @mcp.tool(structured_output=True)
    def broadcast_message(ctx: ToolContext, graph_id: NodeId, revision: Annotated[int, Field(ge=1)],
                          text: Annotated[str, Field(min_length=1, max_length=8000)], request_id: NodeId,
                          topic_id: NodeId | None = None) -> dict[str, object]:
        """Graph 将同一条信息一次性发给所有直连邻居。先确认共享范围，接收者无需自动转发。"""
        return request(ctx, "/graph/send", {"graph_id": graph_id, "revision": revision, "broadcast": True,
                                           "request_id": request_id, "text": text, "topic_id": topic_id}, dispatch=True)

    @mcp.tool(structured_output=True)
    def read_graph_messages(ctx: ToolContext, after: Annotated[int, Field(ge=0)] = 0) -> dict[str, object]:
        """Graph 读取当前会话的未确认消息。处理后再次传回 next_after，确认已读并释放消息容量。"""
        return request(ctx, "/graph/messages", {"after": after})

    @mcp.tool(structured_output=True)
    def configure_graph(ctx: ToolContext, graph_id: NodeId, template: Literal["mesh", "ring", "custom"],
                        revision: Annotated[int, Field(ge=1)], edges: list[GraphEdge] | None = None,
                        links: list[TreeLink] | None = None) -> dict[str, object]:
        """仅在用户要求改图且 can_manage_graph 为真时调用。Hybrid 使用 custom，完整传入层级 links 和平级 edges。"""
        if links is not None and edges is None:
            raise ToolError("请同时提供完整的 links 和 edges")
        return request(ctx, "/graph", {"graph_id": graph_id, "template": template, "revision": revision,
                                       "edges": [edge.model_dump() for edge in edges or []],
                                       "links": None if links is None else [link.model_dump() for link in links]})

    @mcp.tool(structured_output=True)
    def delegate(ctx: ToolContext, child_id: NodeId, instruction: Instruction, context: Context = "",
                 workspace_access: Literal["read", "write"] = "write",
                 delivery_policy: Literal["private","inherit_on_takeover","share_upstream"] = "inherit_on_takeover",
                 read_files: Files | None = None, write_files: Files | None = None,
                 topology_revision: Annotated[int, Field(ge=0)] | None = None,
                 request_id: NodeId | None = None, binding_id: NodeId | None = None,
                 upstream: TaskStage | None = None,
                 stage_timeout_seconds: Annotated[int, Field(ge=1)] | None = None,
                 task_timeout_seconds: Annotated[int, Field(ge=1)] | None = None,
                 background: bool = False) -> dict[str, object]:
        """向直属下级委托。纯只读用 workspace_access=read，默认独占写。background=true 可继续当前阶段，注意 workspace_notice。"""
        return request(ctx, "/delegate", {
            "child_id": child_id, "instruction": instruction, "context": context,
            "workspace_access": workspace_access, "delivery_policy":delivery_policy,
            "read_files": read_files, "write_files": write_files,
            "topology_revision": topology_revision, "request_id": request_id, "binding_id": binding_id,
            "upstream": upstream.model_dump() if upstream else None,
            "stage_timeout_seconds": stage_timeout_seconds,
            "task_timeout_seconds": task_timeout_seconds,
            "background": background,
        }, dispatch=True)

    @mcp.tool(structured_output=True)
    def delegate_many(
        ctx: ToolContext,
        tasks: Annotated[list[DelegationTask], Field(min_length=2)],
        topology_revision: Annotated[int, Field(ge=0)] | None = None,
        request_id: NodeId | None = None,
        upstream: TaskStage | None = None,
        background: bool = False,
        dispatch_policy: Literal["atomic","best_effort","wait_available"] = "atomic",
    ) -> dict[str, object]:
        """向多个直属下级并行派发。带 upstream 时，background=true 可继续本阶段并逐个处理回包。"""
        return request(ctx, "/delegate-many", {
            "dispatch_policy":dispatch_policy, "tasks": [task.model_dump() for task in tasks], "topology_revision": topology_revision,
            "request_id": request_id, "upstream": upstream.model_dump() if upstream else None, "background": background,
        }, dispatch=True)

    @mcp.tool(structured_output=True)
    def send_task_message(ctx: ToolContext, task_id: NodeId, kind: Literal["note", "question", "answer", "progress"],
                          text: Annotated[str, Field(min_length=1, max_length=8000)],
                          request_id: NodeId | None = None) -> dict[str, object]:
        """给委托另一方排入消息。重试同一条消息时沿用原 request_id。"""
        return request(ctx, "/task-message", {"task_id": task_id, "kind": kind, "text": text,
                                              "request_id": request_id}, dispatch=True)

    @mcp.tool(structured_output=True)
    def read_task_updates(ctx: ToolContext, task_id: NodeId,
                          after: Annotated[int, Field(ge=0)] = 0) -> dict[str, object]:
        """立即读取任务入站消息、Graph 同话题消息及已到达的分工结果。处理后下次传入 next_after。"""
        return request(ctx, "/task-updates", {"task_id": task_id, "after": after})

    @mcp.tool(structured_output=True)
    def wait_task_updates(ctx: ToolContext, upstream: TaskStage,
                          after: Annotated[int, Field(ge=0)] = 0,
                          progress: Annotated[str, Field(max_length=8000)] = "") -> dict[str, object]:
        """有新消息时立即返回，否则交回当前阶段，第一条更新到达后恢复。"""
        worker = client if desktop_database is None else _desktop_session(port, desktop_database, ctx, returning=upstream)
        return _session_request(worker, "/wait-updates", {
            "upstream": upstream.model_dump(), "after": after, "progress": progress,
        })

    @mcp.tool(structured_output=True)
    def claim_task(ctx: ToolContext, expected: TaskStage | None = None) -> dict[str, object]:
        """领取或恢复 Tree 委托、Graph 协作请求。自动领取时携带指定 expected。message_wake 只按通知读取消息，不调用 return_task。"""
        return request(ctx, "/claim", {"expected": expected.model_dump()} if expected else {})

    @mcp.tool(structured_output=True)
    def return_task(
        ctx: ToolContext,
        task: TaskStage,
        status: Literal["completed", "failed", "declined", "needs_clarification"],
        content: Annotated[str, Field(min_length=1, max_length=16000)],
    ) -> dict[str, object]:
        """按 claim_task 的阶段标识回传或拒绝。buffered 且 auto_retry=true 时宿主会自动补传，可结束本轮。"""
        worker = client if desktop_database is None else _desktop_session(port, desktop_database, ctx, returning=task)
        return _session_request(worker, "/result", {**task.model_dump(), "status": status, "content": content})

    @mcp.tool(structured_output=True)
    def request_time_extension(ctx: ToolContext, task: TaskStage, requested_seconds: Annotated[int, Field(ge=1)],
                               reason: Annotated[str, Field(min_length=1, max_length=2000)],
                               progress: Annotated[str, Field(max_length=8000)] = "") -> dict[str, object]:
        """硬截止前可向任务发起者申请续跑，软超时仍可申请，交回控制权。requested_seconds 是下阶段所需秒数。"""
        worker = client if desktop_database is None else _desktop_session(port, desktop_database, ctx, returning=task)
        return _session_request(worker, "/extension-request", {**task.model_dump(), "requested_seconds": requested_seconds,
                                                              "reason": reason, "progress": progress})

    @mcp.tool(structured_output=True)
    def decide_time_extension(ctx: ToolContext, task_id: NodeId, event_seq: Annotated[int, Field(ge=1)],
                              approved_seconds: Annotated[int, Field(ge=0)],
                              total_extension_seconds: Annotated[int, Field(ge=0)] = 0,
                              upstream: TaskStage | None = None) -> dict[str, object]:
        """审批加时。event_seq 取 result_seq，approved_seconds=0 拒绝。嵌套审批后 upstream_status=running 则继续当前阶段。"""
        return request(ctx, "/extension-decision", {"task_id": task_id, "event_seq": event_seq,
                                                    "approved_seconds": approved_seconds,
                                                    "total_extension_seconds": total_extension_seconds,
                                                    "upstream": upstream.model_dump() if upstream else None})

    @mcp.tool(structured_output=True)
    def get_batch_status(ctx: ToolContext, batch_id: NodeId, acknowledge: bool = False) -> dict[str, object]:
        """查询本会话发起的批次。可确认已到达的回包；finished 表示所有子任务均已结束，可据已有产物汇总。"""
        return request(ctx, "/batch-status", {"batch_id": batch_id, "acknowledge": acknowledge})

    @mcp.tool(structured_output=True)
    def request_recovery_probe(ctx: ToolContext, session_id: str) -> dict[str, object]:
        """请求探测直属下级或 Hybrid 管理员同组节点的额度。检查 presence.quota_probe，遵守重置时间与退避，不强制解暂停。"""
        return request(ctx, "/quota-probe", {"session_id": session_id})

    @mcp.tool(structured_output=True)
    def control_node(ctx: ToolContext, action: Literal["suspend", "resume"], reason: str = "") -> dict[str, object]:
        """仅控制本节点。限额或需离线时 suspend 并写明 reason，停止当前工作。可用后 resume，再重新领取。"""
        return request(ctx, "/node-control", {"action": action, "reason": reason})

    @mcp.tool(structured_output=True)
    def control_task(ctx: ToolContext, task_id: NodeId,
                     action: Literal["suspend", "resume", "takeover", "inspect", "finish", "extend"],
                     reason: str = "", output: str = "", seconds: int | None = None,
                     alert_seq: int | None = None) -> dict[str, object]:
        """发起者暂停或恢复直属任务。软超时用 extend 传最新 alert_seq 和 seconds 续时，或确认原执行者停止后 takeover 接管。inspect 收集下游，can_finish 后 finish 提交 output。硬超时只读回收成果。"""
        return request(ctx, "/task-control", {"task_id": task_id, "action": action, "reason": reason, "output": output,
                                               "seconds": seconds, "alert_seq": alert_seq})

    @mcp.tool(structured_output=True)
    def get_task_status(ctx: ToolContext, task_id: NodeId, acknowledge: bool = False) -> dict[str, object]:
        """按 ID 读取当前会话参与的任务和回包。发起方可设 acknowledge=true，确认本条回包并释放一个收件位。"""
        return request(ctx, "/task-status", {"task_id": task_id, "acknowledge": acknowledge})

    @mcp.tool(structured_output=True)
    def provide_clarification(ctx: ToolContext, task_id: NodeId, context: Instruction,
                              event_seq: Annotated[int, Field(ge=1)] | None = None,
                              upstream: TaskStage | None = None) -> dict[str, object]:
        """为 needs_clarification 的任务补充信息。嵌套任务带 upstream，upstream_status=running 则继续当前阶段。"""
        return request(ctx, "/clarify", {
            "task_id": task_id, "context": context, "event_seq": event_seq,
            "upstream": upstream.model_dump() if upstream else None,
        })

    if can_manage_tree:
        @mcp.tool(structured_output=True)
        def configure_tree(
            ctx: ToolContext,
            template: Literal["star", "chain", "custom"],
            revision: Annotated[int, Field(ge=1)],
            order: list[NodeId] | None = None,
            links: list[TreeLink] | None = None,
        ) -> dict[str, object]:
            """用户要求切换模板或替换整棵树时调用。先读取版本。链型提供从根开始的顺序，自定义树提供全部绑定。"""
            return request(ctx, "/tree", {
                "template": template, "revision": revision, "order": order or [],
                "links": [link.model_dump() for link in links or []],
            })

        @mcp.tool(structured_output=True)
        def move_tree_node(
            ctx: ToolContext,
            child_id: NodeId, parent_id: Annotated[str, Field(max_length=64)],
            revision: Annotated[int, Field(ge=1)],
        ) -> dict[str, object]:
            """用户要求调整一个节点的上级时调用。先读取版本。空 parent_id 摘下叶节点，其余关系保持不变。"""
            return request(ctx, "/tree/move", {
                "child_id": child_id, "parent_id": parent_id, "revision": revision,
            })

    return mcp


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harness", choices=("python", "codex"), default="python",
                        help="codex 模式提供已有会话工具，由 Codex 创建原生子 Agent")
    parser.add_argument("--port", type=int, help="本机 Harness 服务端口")
    parser.add_argument("--session", help="使用已有的本机会话名称和凭据")
    parser.add_argument("--desktop-root", action="store_true", help="按 Codex 请求身份接入已绑定的桌面对话")
    parser.add_argument("--run-timeout", type=float, default=240, help="等待预配置 Tree 或 Graph 回答的秒数")
    args = parser.parse_args()
    if not math.isfinite(args.run_timeout) or args.run_timeout <= 0:
        parser.error("--run-timeout 须为有限的正数")
    try:
        load_env()
        token = os.getenv("AGENT_MCP_SESSION_TOKEN", "")
        if args.desktop_root:
            if args.harness != "codex" or token or args.session:
                raise ValueError("--desktop-root 须用于 Codex，且无需提供会话凭据")
            from threading import Event, Thread
            server = make_mcp_server(args.port, harness="codex", desktop_database=database())
            stop = Event()

            def heartbeat():
                from .host.instances import registry, directory
                while not stop.is_set():
                    try:
                        for name in ("release", *registry()):
                            path = directory(name) / "data/tree-node-codex/.adapter-active"
                            path.parent.mkdir(parents=True, exist_ok=True)
                            path.touch()
                    except (OSError, ValueError):
                        pass
                    stop.wait(5)

            Thread(target=heartbeat, daemon=True).start()
            try:
                server.run(transport="stdio")
            finally:
                stop.set()
            return
        if token and args.session:
            raise ValueError("--session 和 AGENT_MCP_SESSION_TOKEN 只需设置一种")
        if args.session:
            token = load_credentials(args.session, args.port)["token"]
        server = make_mcp_server(args.port, session_token=token, run_timeout=args.run_timeout, harness=args.harness)
        presence = nullcontext()
        if args.harness == "codex":
            client = SessionClient(args.port, token)
            _session_request(client, "/runtime", {"backend": "codex"})
            presence = WorkerPresence(client)
        with presence:
            server.run(transport="stdio")
    except (ToolError, SessionRequestError, RuntimeError, OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
