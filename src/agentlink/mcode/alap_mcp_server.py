"""MCP stdio server that exposes the real AgentLink collaboration tools to MiniMax Code.

Every tool name below is the name used by the shared collaboration Skill body,
so the Skill text stays truthful for this harness. The server keeps the session
token to itself: the model only ever sends task identifiers and content.

Protocol: newline delimited JSON-RPC 2.0 over stdin/stdout, MCP protocol
revision 2024-11-05. Standard library only.
"""

from __future__ import annotations

import json
import sys
import traceback

from .alap_core import (
    ADAPTER_VERSION,
    AlapClient,
    HostError,
    Store,
    decorate_skill,
    is_quota_error,
    load_config,
    manifest_for,
    redact,
    resolve_origin,
)

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "agentlink-alap"

TEXT = {"type": "string"}
ID = {"type": "string", "minLength": 1, "maxLength": 64}
CURSOR = {"type": "integer", "minimum": 0}
POSITIVE = {"type": "integer", "minimum": 1}
FILES = {"type": "array", "maxItems": 64, "items": {"type": "string", "maxLength": 512}}
ACCESS = {"type": "string", "enum": ["read", "write"]}


def obj(properties, required=None):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties.keys()) if required is None else required,
        "additionalProperties": False,
    }


TOOLS = [
    {
        "name": "tree_claim_task",
        "description": "领取或取回当前会话的委派任务。ALAP 模式下任务已由适配器领取，本工具直接返回已领取的任务正文、共享 Skill 与参数换算；没有任务时返回 task 为空。",
        "inputSchema": obj({"expected": {"type": "object"}}, []),
    },
    {
        "name": "tree_return_task",
        "description": "回传当前委派任务的执行结果。沿用同一 task_id、attempt 与 stage，成功状态为 completed；额度耗尽时上报 suspended。",
        "inputSchema": obj({
            "task_id": ID,
            "attempt": POSITIVE,
            "stage": POSITIVE,
            "status": {"type": "string", "enum": ["completed", "failed", "suspended"]},
            "content": TEXT,
        }, ["content"]),
    },
    {
        "name": "tree_load_skill",
        "description": "读取当前协作组的共享 Skill 正文，以及本端真实的工具名与参数换算。普通问答无需加载。",
        "inputSchema": obj({}),
    },
    {
        "name": "tree_list_children",
        "description": "查看自身身份、改树权限、直属下级能力、负载、绑定 ID 和拓扑版本。先查 query_context 的近期查询与成本提示。",
        "inputSchema": obj({}),
    },
    {
        "name": "tree_delegate_many",
        "description": "向直属下级派发任务。领取后的委派自动关联本阶段；用树版本、绑定 ID 和稳定的 request_id。",
        "inputSchema": obj({
            "topology_revision": CURSOR,
            "request_id": ID,
            "tasks": {
                "type": "array",
                "minItems": 1,
                "items": obj({
                    "child_id": ID,
                    "binding_id": ID,
                    "instruction": TEXT,
                    "context": TEXT,
                    "workspace_access": ACCESS,
                    "read_files": FILES,
                    "write_files": FILES,
                    "stage_timeout_seconds": POSITIVE,
                    "task_timeout_seconds": POSITIVE,
                }, ["child_id", "binding_id", "instruction"]),
            },
        }, ["tasks"]),
    },
    {
        "name": "tree_configure",
        "description": "仅根节点按用户明确指令改树。先确认 can_manage_tree 和 revision。chain 传根起始的 order，custom 传全部 links。",
        "inputSchema": obj({
            "revision": CURSOR,
            "template": {"type": "string", "enum": ["star", "chain", "custom"]},
            "order": {"type": "array", "items": ID},
            "links": {"type": "array", "items": obj({"parent_id": ID, "child_id": ID})},
        }, ["revision", "template"]),
    },
    {
        "name": "tree_move_node",
        "description": "仅根节点按用户要求移动节点。省略 parent_id 时解除该节点的上级绑定。",
        "inputSchema": obj({"revision": CURSOR, "child_id": ID, "parent_id": ID}, ["revision", "child_id"]),
    },
    {
        "name": "tree_send_message",
        "description": "向指定任务的另一方发送消息，重试请沿用 request_id。",
        "inputSchema": obj({
            "task_id": ID,
            "kind": {"type": "string", "enum": ["note", "question", "answer", "progress"]},
            "text": {"type": "string", "minLength": 1, "maxLength": 8000},
            "request_id": ID,
        }, ["task_id", "kind", "text"]),
    },
    {
        "name": "tree_read_updates",
        "description": "立即读取任务消息、Graph 同话题消息和分工回包。处理后用 next_after 继续读。",
        "inputSchema": obj({"after": CURSOR, "task_id": ID}, ["after"]),
    },
    {
        "name": "tree_wait_updates",
        "description": "无独立工作可做时等下一条消息。有未读更新就立即返回，否则结束当前阶段并在收到更新后续跑。",
        "inputSchema": obj({"after": CURSOR, "progress": {"type": "string", "maxLength": 8000}}, ["after"]),
    },
    {
        "name": "tree_request_time_extension",
        "description": "为本阶段申请加时，说明原因和进度。宿主会在必要时回收。",
        "inputSchema": obj({
            "task_id": ID,
            "attempt": POSITIVE,
            "stage": POSITIVE,
            "requested_seconds": POSITIVE,
            "reason": TEXT,
            "progress": TEXT,
        }, ["task_id", "attempt", "stage", "requested_seconds"]),
    },
    {
        "name": "tree_request_recovery_probe",
        "description": "请求探测直属下级或 Hybrid 管理员同组节点的额度，检查 presence.quota_probe。不可强制恢复。",
        "inputSchema": obj({"session_id": ID}, ["session_id"]),
    },
    {
        "name": "tree_control_node",
        "description": "本节点额度耗尽时 suspend 并说明 reason，停止工作。恢复可用后 resume 再领取。",
        "inputSchema": obj({"action": {"type": "string", "enum": ["suspend", "resume"]}, "reason": TEXT}, ["action"]),
    },
    {
        "name": "tree_control_task",
        "description": "发起人暂停或恢复直属任务。软超时可用 extend 传最新 alert_seq 和 seconds 续时。确认执行者停止后 takeover 接管，inspect 查看下游，can_finish 后 finish 提交 output。",
        "inputSchema": obj({
            "task_id": ID,
            "action": {"type": "string", "enum": ["suspend", "resume", "takeover", "inspect", "finish", "extend"]},
            "reason": TEXT,
            "output": TEXT,
            "seconds": POSITIVE,
            "alert_seq": POSITIVE,
        }, ["task_id", "action"]),
    },
    {
        "name": "graph_get",
        "description": "查看 Graph 或 Hybrid 邻居能力、负载、图版本、未读消息及 query_context。先查近期查询与成本提示，再决定是否派发。",
        "inputSchema": obj({}),
    },
    {
        "name": "graph_request",
        "description": "向 Graph 或 Hybrid 的 peers 中的平级节点或下级发起异步协作。先用 graph_get 确认目标，重试沿用原 request_id。",
        "inputSchema": obj({
            "graph_id": ID,
            "revision": POSITIVE,
            "request_id": ID,
            "tasks": {
                "type": "array",
                "minItems": 1,
                "maxItems": 31,
                "items": obj({
                    "peer_id": ID,
                    "binding_id": ID,
                    "instruction": TEXT,
                    "context": TEXT,
                    "workspace_access": ACCESS,
                    "read_files": FILES,
                    "write_files": FILES,
                    "stage_timeout_seconds": POSITIVE,
                    "task_timeout_seconds": POSITIVE,
                }, ["peer_id", "instruction"]),
            },
        }, ["tasks"]),
    },
    {
        "name": "graph_send",
        "description": "给直连邻居发 Graph 消息，关联话题可传 topic_id。需要启动回合交付成果时用 graph_request。",
        "inputSchema": obj({
            "graph_id": ID,
            "revision": POSITIVE,
            "request_id": ID,
            "text": {"type": "string", "minLength": 1, "maxLength": 8000},
            "topic_id": ID,
            "peer_id": ID,
        }, ["text"]),
    },
    {
        "name": "graph_broadcast",
        "description": "把同一条消息发到所有直连邻居的收件箱。",
        "inputSchema": obj({
            "graph_id": ID,
            "revision": POSITIVE,
            "request_id": ID,
            "text": {"type": "string", "minLength": 1, "maxLength": 8000},
            "topic_id": ID,
        }, ["text"]),
    },
    {
        "name": "graph_messages",
        "description": "读取 Graph 消息，首次 after 为 0，处理后用 next_after 再次读取并确认。",
        "inputSchema": obj({"after": CURSOR}, ["after"]),
    },
    {
        "name": "graph_configure",
        "description": "用户明确要求且 graph_get 显示 can_manage_graph 时调整图，Hybrid 用 custom，完整传入 links 层级边及 edges 平级边。",
        "inputSchema": obj({
            "graph_id": ID,
            "revision": POSITIVE,
            "template": {"type": "string", "enum": ["mesh", "ring", "custom"]},
            "links": {"type": "array", "items": obj({"parent_id": ID, "child_id": ID})},
            "edges": {"type": "array", "items": obj({"source_id": ID, "target_id": ID})},
        }, ["graph_id", "revision", "template"]),
    },
    {
        "name": "graph_task_status",
        "description": "查询本人参与的任务。发起人处理后用 acknowledge=true 确认回包。",
        "inputSchema": obj({"task_id": ID, "acknowledge": {"type": "boolean"}}, ["task_id"]),
    },
    {
        "name": "graph_batch_status",
        "description": "查询本人发起的批次，处理后用 acknowledge=true 释放回包容量。",
        "inputSchema": obj({"batch_id": ID, "acknowledge": {"type": "boolean"}}, ["batch_id"]),
    },
    {
        "name": "graph_clarify",
        "description": "向等待澄清的请求补充信息，event_seq 取当前 result_seq。",
        "inputSchema": obj({"task_id": ID, "event_seq": POSITIVE, "context": TEXT}, ["task_id", "context"]),
    },
    {
        "name": "graph_decide_extension",
        "description": "审批请求的加时申请，approved_seconds 为 0 时拒绝。",
        "inputSchema": obj({
            "task_id": ID,
            "event_seq": POSITIVE,
            "approved_seconds": CURSOR,
            "total_extension_seconds": CURSOR,
        }, ["task_id", "event_seq"]),
    },
    {
        "name": "alap_status",
        "description": "查看适配器与宿主的当前状态：连接、忙闲、租约、本地待办任务和原生会话标识。不包含凭据。",
        "inputSchema": obj({}),
    },
    {
        "name": "alap_pending",
        "description": "主动检查一次宿主队列里是否有派给本会话的委派。返回宿主事件，不含任务正文。",
        "inputSchema": obj({}),
    },
    {
        "name": "alap_fetch_task",
        "description": "取回已领取的委派任务正文、共享 Skill 与参数换算。Stop 钩子提示收到委派时调用本工具。",
        "inputSchema": obj({}),
    },
]


class AdapterError(Exception):
    pass


class Context:
    """Holds the local state. Construction never fails, so the MCP server can
    always start and report a precise error per tool call instead."""

    def __init__(self, store=None):
        self.store = store or Store()
        self.config = {}
        self.origin = ""
        self.client = None
        self.startup_error = None
        try:
            self.config = load_config()
            self.origin = resolve_origin(self.config)
            self.client = AlapClient(self.origin, token=self.store.credential("token"))
        except Exception as error:
            self.startup_error = AdapterError(str(error))

    def require_session(self):
        if self.startup_error:
            raise self.startup_error
        if not self.store.credential("token"):
            raise AdapterError(
                "未定位到已接入的原会话，请在协作面板添加历史会话，收到 Stop 钩子任务时附带 alap_route。"
            )
        return self.client


def _payload(ctx):
    return ctx.require_session()


def tool_tree_load_skill(ctx, args):
    client = _payload(ctx)
    skill = client.load_skill()
    topology = "tree"
    try:
        children = client.session("/task-children")
        topology = children.get("topology") or "tree"
    except HostError:
        pass
    return decorate_skill(skill, topology)


def tool_tree_claim_task(ctx, args):
    client = _payload(ctx)
    native_session_id = ctx.store.credential("native_session_id")
    pending = ctx.store.pending_task(native_session_id)
    if pending:
        return {"task": pending["payload"], "source": "adapter"}
    event = client.pending().get("event")
    if not event or event.get("type") != "task.available":
        return {"task": None}
    expected = event.get("expected") or {}
    connection_id = ctx.store.credential("connection_id")
    claimed = client.claim(connection_id, expected, include_skill=True)
    task = claimed.get("task")
    if not task:
        return {"task": None}
    topology = (task.get("skill") or {}).get("topology") or "tree"
    task = decorate_skill(task, topology)
    task["native_session_id"] = native_session_id
    ctx.store.put_task(task.get("task_id") or expected.get("task_id"),
                       expected.get("attempt", 1), expected.get("stage", 1),
                       event.get("event_id"), task)
    return {"task": task, "source": "claimed"}


def tool_tree_return_task(ctx, args):
    client = _payload(ctx)
    native_session_id = ctx.store.credential("native_session_id")
    pending = ctx.store.pending_task(native_session_id)
    task_id = args.get("task_id") or (pending or {}).get("task_id")
    if not task_id:
        raise AdapterError("缺少 task_id，且本地没有待回传的任务")
    attempt = args.get("attempt") or (pending or {}).get("attempt") or 1
    stage = args.get("stage") or (pending or {}).get("stage") or 1
    content = args.get("content")
    status = args.get("status") or "completed"
    if status == "completed" and is_quota_error(content):
        status = "suspended"
    if status == "suspended":
        response = client.report_quota(task_id, attempt, stage)
    else:
        response = client.result(task_id, attempt, stage, status, content)
    ctx.store.set_task_status(task_id, "returned", {"status": status})
    return {"task_id": task_id, "attempt": attempt, "stage": stage, "status": status,
            "host_response": redact(response)}


def tool_tree_list_children(ctx, args):
    return _payload(ctx).session("/task-children")


def tool_tree_delegate_many(ctx, args):
    client = _payload(ctx)
    tasks = args.get("tasks") or []
    fields = {k: v for k, v in args.items() if k != "tasks"}
    upstream = fields.pop("upstream", None)
    if len(tasks) == 1:
        body = dict(fields)
        body.update(tasks[0])
        body["upstream"] = upstream
        body["background"] = bool(upstream)
        return client.session("/delegate", body)
    body = dict(fields)
    body["tasks"] = tasks
    body["upstream"] = upstream
    body["background"] = bool(upstream)
    return client.session("/delegate-many", body)


def tool_tree_configure(ctx, args):
    return _payload(ctx).session("/tree", args)


def tool_tree_move_node(ctx, args):
    return _payload(ctx).session("/tree/move", args)


def tool_tree_send_message(ctx, args):
    return _payload(ctx).session("/task-message", args)


def tool_tree_read_updates(ctx, args):
    body = {"after": args.get("after", 0)}
    if args.get("task_id"):
        body["task_id"] = args["task_id"]
    return _payload(ctx).session("/task-updates", body)


def tool_tree_wait_updates(ctx, args):
    body = {"after": args.get("after", 0)}
    if args.get("progress"):
        body["progress"] = args["progress"]
    return _payload(ctx).session("/wait-updates", body)


def tool_tree_request_time_extension(ctx, args):
    return _payload(ctx).session("/extension-request", args)


def tool_tree_request_recovery_probe(ctx, args):
    return _payload(ctx).session("/quota-probe", args)


def tool_tree_control_node(ctx, args):
    return _payload(ctx).session("/node-control", args)


def tool_tree_control_task(ctx, args):
    return _payload(ctx).session("/task-control", args)


def tool_graph_get(ctx, args):
    return _payload(ctx).session("/graph/describe")


def tool_graph_request(ctx, args):
    return _payload(ctx).session("/graph/request", args)


def tool_graph_send(ctx, args):
    body = dict(args)
    body["broadcast"] = False
    return _payload(ctx).session("/graph/send", body)


def tool_graph_broadcast(ctx, args):
    body = dict(args)
    body["broadcast"] = True
    return _payload(ctx).session("/graph/send", body)


def tool_graph_messages(ctx, args):
    return _payload(ctx).session("/graph/messages", args)


def tool_graph_configure(ctx, args):
    return _payload(ctx).session("/graph", args)


def tool_graph_task_status(ctx, args):
    return _payload(ctx).session("/task-status", args)


def tool_graph_batch_status(ctx, args):
    return _payload(ctx).session("/batch-status", args)


def tool_graph_clarify(ctx, args):
    return _payload(ctx).session("/clarify", args)


def tool_graph_decide_extension(ctx, args):
    return _payload(ctx).session("/extension-decision", args)


def tool_alap_status(ctx, args):
    if ctx.startup_error:
        return {"error": str(ctx.startup_error), "origin": ctx.origin, "registered": False}
    report = {
        "origin": ctx.origin,
        "registered": bool(ctx.store.credential("token")),
        "native_session_id": ctx.store.credential("native_session_id"),
        "instance_id": ctx.config.get("instance_id"),
        "generation": ctx.store.credential("generation"),
        "connection_id": ctx.store.credential("connection_id"),
        "state": ctx.store.state("state"),
        "sequence": ctx.store.state("sequence"),
        "lease_seconds": ctx.store.state("lease_seconds"),
        "manifest": manifest_for(ctx.config),
    }
    pending = ctx.store.pending_task(ctx.store.credential("native_session_id"))
    report["pending_task"] = pending.get("task_id") if pending else None
    if ctx.store.credential("token"):
        try:
            live = ctx.client.status()
            report["host"] = {
                "state": live.get("state"),
                "presence": live.get("presence"),
                "sequence": live.get("sequence"),
                "generation": live.get("generation"),
                "lease_seconds": live.get("lease_seconds"),
            }
        except HostError as error:
            report["host"] = {"error": error.code or error.message}
    return report


def tool_alap_pending(ctx, args):
    return _payload(ctx).pending()


def tool_alap_fetch_task(ctx, args):
    pending = ctx.store.pending_task(ctx.store.credential("native_session_id"))
    if not pending:
        return {"task": None}
    return {"task": pending["payload"], "attempt": pending["attempt"], "stage": pending["stage"]}


HANDLERS = {
    "tree_load_skill": tool_tree_load_skill,
    "tree_claim_task": tool_tree_claim_task,
    "tree_return_task": tool_tree_return_task,
    "tree_list_children": tool_tree_list_children,
    "tree_delegate_many": tool_tree_delegate_many,
    "tree_configure": tool_tree_configure,
    "tree_move_node": tool_tree_move_node,
    "tree_send_message": tool_tree_send_message,
    "tree_read_updates": tool_tree_read_updates,
    "tree_wait_updates": tool_tree_wait_updates,
    "tree_request_time_extension": tool_tree_request_time_extension,
    "tree_request_recovery_probe": tool_tree_request_recovery_probe,
    "tree_control_node": tool_tree_control_node,
    "tree_control_task": tool_tree_control_task,
    "graph_get": tool_graph_get,
    "graph_request": tool_graph_request,
    "graph_send": tool_graph_send,
    "graph_broadcast": tool_graph_broadcast,
    "graph_messages": tool_graph_messages,
    "graph_configure": tool_graph_configure,
    "graph_task_status": tool_graph_task_status,
    "graph_batch_status": tool_graph_batch_status,
    "graph_clarify": tool_graph_clarify,
    "graph_decide_extension": tool_graph_decide_extension,
    "alap_status": tool_alap_status,
    "alap_pending": tool_alap_pending,
    "alap_fetch_task": tool_alap_fetch_task,
}


def write(message):
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def call_tool(ctx, name, arguments):
    handler = HANDLERS.get(name)
    if handler is None:
        raise AdapterError("未知的工具：%s" % name)
    try:
        from .alap_core import state_home, history_store
        import os
        arguments = dict(arguments or {})
        route = arguments.pop("alap_route", None)
        native = os.environ.get("MCODE_SESSION_ID") or os.environ.get("MINIMAX_SESSION_ID")
        if route or native:
            stores = []
            if native:
                store = history_store(native)
                if store:
                    stores.append(store)
            else:
                stores = [Store(p.parent) for p in (state_home()/"history").glob("*/credentials.db")]
            matches = [st for st in stores if st.state("active") and (not route or
                       (st.pending_task(st.credential("native_session_id")) or {}).get("task_id") == route)]
            if len(matches) == 1:
                ctx = Context(matches[0])
            elif route or ctx.store.credential("native_session_id") != native:
                raise AdapterError("无法确认当前会话，请使用 Stop 钩子提供的任务路由")
        result = handler(ctx, arguments)
        return {"content": [{"type": "text", "text": json.dumps(redact(result), ensure_ascii=False)}],
                "isError": False}
    except HostError as error:
        payload = {"error": error.message or error.code, "code": error.code, "status": error.status}
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                "isError": True}
    except AdapterError as error:
        return {"content": [{"type": "text", "text": json.dumps({"error": str(error)}, ensure_ascii=False)}],
                "isError": True}


def handle(message, ctx):
    method = message.get("method")
    params = message.get("params") or {}
    if method == "initialize":
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": ADAPTER_VERSION},
        }
    if method == "tools/list":
        for tool in TOOLS:
            tool["inputSchema"].setdefault("properties", {})["alap_route"] = {
                "type":"string", "description":"原会话 Stop 钩子提供的任务路由，本次任务每次调用均携带"}
        return {"tools": TOOLS}
    if method == "tools/call":
        return call_tool(ctx, params.get("name"), params.get("arguments"))
    if method == "ping":
        return {}
    if method == "resources/list":
        return {"resources": []}
    if method == "prompts/list":
        return {"prompts": []}
    raise KeyError(method or "missing method")


def main():
    ctx = Context()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        message_id = message.get("id")
        if message_id is None:
            # Notification: no response.
            try:
                handle(message, ctx)
            except Exception:
                pass
            continue
        try:
            result = handle(message, ctx)
            write({"jsonrpc": "2.0", "id": message_id, "result": result})
        except KeyError as error:
            write({"jsonrpc": "2.0", "id": message_id,
                   "error": {"code": -32601, "message": "Method not found: %s" % error}})
        except Exception as error:  # pragma: no cover - defensive
            traceback.print_exc(file=sys.stderr)
            write({"jsonrpc": "2.0", "id": message_id,
                   "error": {"code": -32603, "message": str(error)}})


if __name__ == "__main__":
    main()
