"""One Codex stdio endpoint. Resolve identity from metadata and route each call locally."""
import inspect
import json
import os
import sqlite3
from threading import Event, Thread
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path

from agent_harness.profiles import panel_ports

from agent_mcp import MCPServer, ToolContext, ToolError, make_mcp_server, _desktop_session, _session_request

Service = str
current = ContextVar("desktop_client")


def release_supports(name):
    return not name.startswith("board_") and name != "wait_collaboration_events"


def compatible(data):
    if not isinstance(data, dict):
        return data
    result = dict(data)
    if result.pop("board_refs", None) is not None:
        raise ToolError("发行版不支持 board_refs")
    if "tasks" in result:
        result["tasks"] = [compatible(item) for item in result["tasks"]]
    return result


class RoutedClient:
    def __init__(self, client, service):
        self.client = client
        self.service = service

    def request(self, endpoint, data=None, **kw):
        if endpoint == "/claim":
            data = {**data, "include_skill": True}
        return self.client.request(endpoint, compatible(data) if self.service.startswith("release") else data, **kw)

    def dispatch(self, endpoint, data):
        return self.client.dispatch(endpoint, compatible(data) if self.service.startswith("release") else data)


def bindings(services, ctx, stage=None):
    thread = (ctx.request_context.meta or {}).get("threadId")
    if not isinstance(thread, str) or not thread or len(thread) > 128:
        raise ToolError("缺少 Codex 原生线程身份")
    found = {}
    for name, (port, path) in services.items():
        if not path.exists():
            continue
        try:
            with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=2)) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='codex_tree_sessions'").fetchone():
                    continue
                row = db.execute("""SELECT s.session_id,
                    CASE WHEN s.session_id=g.root_id THEN g.desktop_root ELSE g.desktop_children END
                    FROM codex_tree_sessions s LEFT JOIN agent_session_tree_members m ON m.session_id=s.session_id
                    LEFT JOIN codex_tree_groups g ON g.root_id=m.root_id WHERE s.thread_id=?""", (thread,)).fetchone()
                if not row:
                    continue
                tasks = db.execute("""SELECT id,attempt,stage,status FROM agent_tasks
                    WHERE child_id=? AND status IN ('running','overdue','buffered','queued','resumable')""",
                                   (row[0],)).fetchall()
                active = any(t[3] in ("running", "overdue") for t in tasks)
                matches = bool(stage and any(stage.task_id == t[0] for t in tasks))
                if stage and stage.task_id.startswith("mail-") and db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='message_wakes'").fetchone():
                    matches = bool(db.execute("SELECT 1 FROM message_wakes WHERE id=? AND recipient=?",
                                              (stage.task_id, row[0])).fetchone())
                if stage and stage.task_id.startswith("board-") and not name.startswith("release"):
                    matches = bool(db.execute("SELECT 1 FROM board_wakes WHERE id=? AND recipient=?",
                                              (stage.task_id,row[0])).fetchone())
                if row[1] or matches:
                    found[name] = (active, matches)
        except sqlite3.Error as e:
            raise ToolError(f"{name} 绑定库不可读，已停止自动路由") from e
    return found


def choose(found, requested, stage=None):
    if not found:
        raise ToolError("当前线程未以桌面模式绑定，请在对应协作面板保存绑定")
    active = {n for n, (busy, _) in found.items() if busy}
    matches = {n for n, (_, match) in found.items() if match}
    if stage and stage.task_id.startswith("mail-") and not matches:
        raise ToolError("未找到属于当前线程的消息提醒")
    if stage and stage.task_id.startswith("board-") and not matches:
        raise ToolError("未找到属于当前线程的黑板提醒，不能推测来源")
    choices = set(found)
    if active:
        choices &= active
    if matches:
        choices &= matches
    if requested:
        choices &= {requested}
    if len(choices) != 1:
        raise ToolError("服务不明确或与当前委托冲突，请核对 tree_service。绑定服务：" + ", ".join(found))
    return choices.pop()


def with_panel_services(config):
    """Use only the installation's data roots. The local manifest supplies names and ports."""
    result = dict(config)
    if "dev" not in config:
        return result
    def directory(item):
        return Path(item.get("state_root") or Path(item["database"]).parent)
    try:
        ports = panel_ports(directory(config["dev"]).parent)
    except (OSError, ValueError):
        return result
    used = {item["port"] for item in config.values()}
    databases = {Path(item["database"]).resolve() for item in config.values()}
    for name, port in ports.items():
        base = config.get("release" if name.startswith("release") else "dev")
        if not base or name in config or port in used:
            continue
        state = directory(base) / "instances" / name / "data"
        db = state / "harness.db"
        if db.resolve() in databases or not db.resolve().is_relative_to(directory(base).resolve()):
            continue
        result[name] = dict(port=port, database=str(db), state_root=str(state))
        used.add(port)
        databases.add(db.resolve())
    return result


def make_router(services, *, provider=None):
    if len({p for p, _ in services.values()}) != len(services) or len(
            {db.resolve() for _, db in services.values()}) != len(services):
        raise ValueError("服务必须使用独立的端口和数据库")
    source = make_mcp_server(8000, harness="codex", desktop_database=True,
                             desktop_client=lambda *a, **kw: current.get())
    tools = source._tool_manager.list_tools()
    server = MCPServer("agentlink-router")

    def resolve(ctx, requested, stage=None):
        available = provider() if provider else services
        found = bindings(available, ctx, stage)
        name = choose(found, requested, stage)
        port, db = available[name]
        client = _desktop_session(port, db, ctx, returning=stage)
        return RoutedClient(client, name)

    @server.tool(structured_output=True)
    def load_collaboration_skill(ctx: ToolContext, tree_service: Service | None = None) -> dict[str, object]:
        """协作第一步。按原线程查找服务并读取实际拓扑 Skill 和支持的工具。多重绑定时按返回列表指定 tree_service，如 dev2。"""
        found = bindings(provider() if provider else services, ctx)
        if not tree_service and len(found) > 1 and not any(a for a, _ in found.values()):
            return {"services": sorted(found), "selection_required": True}
        client = resolve(ctx, tree_service)
        skill = _session_request(client, "/load-skill", {})
        return {"tree_service": client.service, "skill": skill,
                "tools": [t.name for t in tools if not client.service.startswith("release") or release_supports(t.name)]}

    def register(tool):
        signature = inspect.signature(tool.fn)

        def routed(*args, **kwargs):
            requested = kwargs.pop("tree_service", None)
            values = signature.bind(*args, **kwargs).arguments
            stage = values.get("expected") or values.get("task") or values.get("upstream")
            client = resolve(values["ctx"], requested, stage)
            if client.service.startswith("release") and not release_supports(tool.name):
                raise ToolError("发行版没有该工具，请按 load_collaboration_skill 返回的工具列表操作")
            marker = current.set(client)
            try:
                reply = {**tool.fn(*args, **kwargs), "tree_service": client.service}
                if tool.name == "claim_task" and reply.get("task"):
                    reply["tools"] = [t.name for t in tools if not client.service.startswith("release") or release_supports(t.name)]
                return reply
            finally:
                current.reset(marker)

        routed.__signature__ = signature.replace(parameters=[*signature.parameters.values(),
            inspect.Parameter("tree_service", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=Service | None)])
        routed.__annotations__ = {**tool.fn.__annotations__, "tree_service": Service | None}
        routed.__name__ = tool.name
        server.add_tool(routed, description=tool.description, annotations=tool.annotations, structured_output=True)

    for tool in tools:
        register(tool)
    return server


if __name__ == "__main__":
    config = json.loads(Path(os.getenv("AGENTLINK_ROUTER") or Path.home()/".agentlink-router/services.json").read_text(encoding="utf8"))
    def available():
        return {name: (item["port"], Path(item["database"])) for name, item in with_panel_services(config).items()}
    router = make_router(available(), provider=available)
    stop = Event()

    def heartbeat():
        while not stop.is_set():
            for name, entry in with_panel_services(config).items():
                if not name.startswith("release"):
                    continue
                path = Path(entry.get("state_root",Path(entry["database"]).parent)) / "tree-node-codex/.adapter-active"
                try:
                    if Path(entry["database"]).exists():
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.touch()
                except OSError:
                    pass
            stop.wait(5)

    Thread(target=heartbeat,daemon=True).start()
    try:
        router.run(transport="stdio")
    finally:
        stop.set()
