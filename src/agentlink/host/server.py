import errno
import json
import logging
import os
import socket
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlparse

from agentlink import service, storage
from . import adapter_protocol, instances
from .process_control import controlled_handler
from .config import HOME, database, load_env, port as configured_port
from .codex_panel import CodexPanel
from .codex_rpc import CodexError
from .core import Harness, Store
from .model import Model, ModelError
from .session_protocol import request_limit
from .sessions import DispatchRequestConflict, SessionConflict, TopologyChanged

PROJECT = HOME
PANEL_FILES = {
    "/tree-panel/instances.js": ("instances.js", "text/javascript"),
    "/tree-panel/instances.css": ("instances.css", "text/css"),
    "/tree-panel/rose.css": ("rose.css", "text/css"),
    "/tree-panel/harness": ("harness.html", "text/html"),
    "/tree-panel/harness.js": ("harness.js", "text/javascript"),
    "/tree-panel/harness.css": ("harness.css", "text/css"),
    "/tree-panel": ("index.html", "text/html"),
    "/tree-panel/": ("index.html", "text/html"),
    "/tree-panel/panel.css": ("panel.css", "text/css"),
    "/tree-panel/panel.js": ("panel.js", "text/javascript"),
    "/tree-panel/graph.js": ("graph.js", "text/javascript"),
}


class HarnessHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            super().server_bind()
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE and getattr(exc, "winerror", None) not in (10013, 10048):
                raise
            if not self.auto_port:
                raise OSError("指定端口不可用，请更换 --port") from exc
            self.server_address = ("127.0.0.1", 0)
            super().server_bind()

    def __init__(self, address, harness, *, codex_rpc=None, auto_port=False):
        self.auto_port = auto_port
        self._sessions = harness.sessions
        super().__init__(address, make_handler(harness))
        self.panel = CodexPanel(harness.sessions, PROJECT, self.server_port, rpc=codex_rpc)

    def serve_forever(self, poll_interval=0.5):
        self.panel.start()
        super().serve_forever(poll_interval=poll_interval)

    def server_close(self):
        panel = getattr(self, "panel", None)
        if panel is not None:
            panel.close()
        super().server_close()

    def service_actions(self):
        marker = getattr(self, "stop_file", None)
        if marker and marker.exists():
            self.stop_file = None
            Thread(target=self.shutdown, daemon=True).start()
            return
        try:
            self._sessions.prune_payloads()
        except sqlite3.Error:
            logging.exception("Failed to prune expired session payloads")


def agent_mode_from_environment():
    mode = os.getenv("AGENT_MODE", "single").strip().lower()
    if mode not in ("single", "multi"):
        raise ValueError("AGENT_MODE must be single or multi")
    return mode


def communication_topology_from_environment():
    topology = os.getenv("AGENT_COMMUNICATION_TOPOLOGY", "tree").strip().lower()
    if topology not in ("tree", "graph"):
        raise ValueError("AGENT_COMMUNICATION_TOPOLOGY must be tree or graph")
    return topology


def make_handler(harness):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            # Exclude URLs, request parameters and message bodies from persistent logs.
            return

        def respond(self, status, body):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def read_json(self, path):
            limit = request_limit(path)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if size <= 0 or size > limit:
                    raise ValueError("请求体大小无效")
                obj = json.loads(self.rfile.read(size))
                if not isinstance(obj, dict):
                    raise ValueError("请求体必须是 JSON 对象")
                return obj
            except (ValueError, UnicodeDecodeError):
                raise ValueError(f"请求体必须是有效的 JSON 对象，且不超过 {limit} 字节")

        def session_token(self):
            if not ip_address(self.client_address[0]).is_loopback:
                raise PermissionError("会话协作接口仅接受本机请求")
            scheme, _, token = self.headers.get("Authorization", "").partition(" ")
            return token.strip() if scheme.lower() == "bearer" else ""

        def panel_guard(self, *, write=False):
            if not ip_address(self.client_address[0]).is_loopback:
                raise PermissionError("Tree 面板只接受本机请求")
            host = urlparse("//" + self.headers.get("Host", "")).hostname
            try:
                allowed_host = host == "localhost" or ip_address(host).is_loopback
            except ValueError:
                allowed_host = False
            if not allowed_host:
                raise PermissionError("Tree 面板只接受本机地址")
            if write:
                origin = self.headers.get("Origin")
                if origin and urlparse(origin).netloc.lower() != self.headers.get("Host", "").lower():
                    raise PermissionError("该来源不能修改 Tree 面板")
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("Tree 面板要求 application/json")

        def panel_get(self, url):
            self.panel_guard()
            if url.path == instances.ENDPOINT:
                return self.respond(200, instances.inventory(self))
            if url.path == instances.ENDPOINT + "/status":
                return self.respond(200, self.lifecycle.status())
            if url.path == "/tree-panel/adapter-kit.zip":
                content = Path(__file__).with_name("adapter-kit.zip").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", "attachment; filename=AgentLink-Adapter-Kit.zip")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)
                return
            if url.path == "/tree-panel/api/adapters":
                from .installation import adapter_inventory
                return self.respond(200, adapter_inventory(harness.sessions))
            if url.path in PANEL_FILES:
                filename, content_type = PANEL_FILES[url.path]
                content = (Path(__file__).with_name("panel") / filename).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", f"{content_type}; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)
                return
            panel = self.server.panel
            query = parse_qs(url.query)
            if url.path == "/tree-panel/api/harness":
                from .installation import overview
                return self.respond(200, overview(harness.sessions))
            if url.path == "/tree-panel/api/threads":
                return self.respond(200, panel.threads(query.get("cursor", [None])[0], query.get("search", [None])[0]))
            if url.path == "/tree-panel/api/history":
                return self.respond(200, panel.history(query.get("harness", [""])[0],
                                                       query.get("search", [""])[0], query.get("cursor", [None])[0]))
            if url.path == "/tree-panel/api/external-sessions":
                return self.respond(200, {"sessions": panel.external_sessions(), "names": panel.node_names()})
            if url.path == "/tree-panel/api/session-titles":
                return self.respond(200, {"titles": panel.session_titles(query.get("harness", [""])[0],
                                                                         query.get("native_session_id", []))})
            if url.path == "/tree-panel/api/dsh-desktop-sessions":
                ids = query.get("native_session_id")
                if ids is not None and len(ids) > 64:
                    raise ValueError("一次最多查询 64 个 DeepSeek 会话")
                return self.respond(200, {"sessions": panel.dsh_desktop_sessions(ids)})
            if url.path == "/tree-panel/api/groups":
                return self.respond(200, {"groups": panel.groups()})
            if url.path == "/tree-panel/api/tasks":
                root = query.get("root_id", [""])[0]
                return self.respond(200, {"tasks": panel.tasks(root), "posts": panel.graph_activity(root)})
            self.respond(404, {"error": "接口不存在"})

        def panel_post(self, path, data):
            self.panel_guard(write=True)
            if path == instances.ENDPOINT:
                return instances.operate(self, data)
            panel = self.server.panel
            if path in ("/tree-panel/api/harness", "/tree-panel/api/adapters"):
                from .installation import process
                if (self.headers.get("Origin") != "http://" + self.headers.get("Host", "")
                        or self.headers.get("X-AgentLink-Panel") != "1"):
                    raise PermissionError("请从本机管理页面提交操作")
                if path.endswith("/adapters"):
                    from .installation import manage_adapter
                    return 200, manage_adapter(harness.sessions, data)
                return 200, process(data)
            if path == "/tree-panel/api/node-config":
                if (self.headers.get("Origin") != "http://" + self.headers.get("Host", "")
                        or self.headers.get("X-AgentLink-Panel") != "1"):
                    raise PermissionError("请从本机面板配置节点")
                return 200, panel.node_config(data)
            if path == "/tree-panel/api/groups":
                return 200, panel.save_group(data)
            if path == "/tree-panel/api/session-names":
                return 200, panel.rename_native(data.get("harness"), data.get("native_session_id"), data.get("label"))
            if path == "/tree-panel/api/external-sessions/rename":
                return 200, panel.rename_external(data.get("session_id"), data.get("label"))
            if path == "/tree-panel/api/external-sessions/start":
                return 200, panel.start_external(data.get("session_id"))
            if path == "/tree-panel/api/dsh-desktop-sessions/prepare":
                return 200, panel.prepare_dsh_desktop(data.get("native_session_id"))
            if path == "/tree-panel/api/opencode-sessions/prepare":
                return 200, panel.prepare_opencode(data.get("native_session_id"))
            if path == "/tree-panel/api/resume-node":
                return 200, panel.resume_node(data.get("root_id"), data.get("session_id"), data.get("revision"))
            if path == "/tree-panel/api/enable":
                return 200, panel.enable(data.get("root_id"), data.get("enabled"))
            if path == "/tree-panel/api/unlink":
                return 200, panel.unlink(data.get("root_id"), data.get("revision"))
            if path == "/tree-panel/api/tasks":
                return 201, panel.dispatch(data)
            if path == "/tree-panel/api/root-message":
                return 201, panel.send_to_root(data)
            if path == "/tree-panel/api/session-message":
                return 201, panel.queue_user_message(data, use_skill=data.get("use_skill") is True)
            if path == "/tree-panel/api/grant-time":
                return 200, panel.grant_time(data)
            if path == "/tree-panel/api/ack":
                return 200, panel.acknowledge(data)
            if path == "/tree-panel/api/clarify":
                return 200, panel.clarify(data)
            if path == "/tree-panel/api/extension-decision":
                return 200, panel.decide_extension(data)
            return 404, {"error": "接口不存在"}

        def session_post(self, path, data):
            token = self.session_token()
            if self.headers.get_content_type() != "application/json":
                raise ValueError("会话协作接口要求 application/json")
            sessions = harness.sessions
            if path == "/sessions":
                return 201, sessions.register(data.get("label"))
            if path == "/sessions/runtime":
                return 200, sessions.configure_runtime(
                    token, data.get("backend"), data.get("model_name", ""), data.get("discoverable"),
                    data.get("knowledge_bases"), conversation=data.get("conversation"),
                )
            if path == "/sessions/presence":
                return 200, sessions.worker_presence(token, data.get("lease"), data.get("active"))
            if path == "/sessions/profile":
                return 200, sessions.publish_profile(token, data)
            if path == "/sessions/flow":
                return 200, sessions.inbox_flow(token, data.get("after"), event_seq=data.get("event_seq"))
            if path == "/sessions/tree/create":
                return 201, sessions.create_tree(token, data.get("member_tokens", []), data.get("template", "star"))
            if path == "/sessions/tree":
                return 200, sessions.configure_tree(token, data.get("template"), data.get("order", []),
                                                    data.get("links", []), data.get("revision"))
            if path == "/sessions/tree/move":
                return 200, sessions.move_tree_node(token, data.get("child_id"), data.get("parent_id", ""),
                                                    data.get("revision"))
            if path == "/sessions/graph/create":
                return 201, sessions.create_graph(token, data.get("member_tokens"), data.get("template", "mesh"),
                                                  data.get("edges", []), data.get("manager_id"),
                                                  topology=data.get("topology", "graph"), links=data.get("links"))
            if path == "/sessions/graph":
                if not isinstance(data.get("graph_id"), str) or not data["graph_id"]:
                    raise ValueError("修改连接时须提供当前 graph_id")
                if data.get("links") is not None and "edges" not in data:
                    raise ValueError("请同时提供完整的 links 和 edges")
                return 200, sessions.configure_graph(token, data.get("template"), data.get("edges", []),
                                                     data.get("revision"), graph_id=data.get("graph_id"), links=data.get("links"))
            if path == "/sessions/graph/unlink":
                return 200, sessions.unlink_graph(token, data.get("member_tokens"), data.get("graph_id"),
                                                  data.get("revision"))
            if path == "/sessions/graph/describe":
                return 200, sessions.graph.describe(token)
            if path == "/sessions/collaboration-context":
                return 200, sessions.collaboration_context(token)
            if path == "/sessions/dispatch-task":
                return 201, sessions.dispatch_task(token, data)
            if path == "/sessions/graph/request":
                return 201, sessions.graph.request(token, data.get("tasks"), data.get("graph_id"), data.get("revision"),
                                                   data.get("request_id"), data.get("upstream"), data.get("dispatch_policy","atomic"))
            if path == "/sessions/graph/send":
                return 201, sessions.graph.send(token, data.get("graph_id"), data.get("revision"),
                                                data.get("request_id"), data.get("text"), peer_id=data.get("peer_id"),
                                                broadcast=data.get("broadcast", False), topic_id=data.get("topic_id"))
            if path == "/sessions/graph/messages":
                return 200, sessions.graph.read_messages(token, data.get("after", 0))
            if path in ("/sessions/bind", "/sessions/unbind"):
                return 200, sessions.change_binding(token, data.get("child_token"), bind=path.endswith("/bind"))
            if path == "/sessions/delegate":
                return 201, sessions.delegate(token, data.get("child_id"), data.get("instruction"),
                                              data.get("context", ""), upstream=data.get("upstream"),
                                              topology_revision=data.get("topology_revision"),
                                              binding_id=data.get("binding_id"), request_id=data.get("request_id"),
                                              delivery_policy=data.get("delivery_policy","inherit_on_takeover"),
                                              workspace_access=data.get("workspace_access", "write"),
                                              read_files=data.get("read_files"), write_files=data.get("write_files"),
                                              stage_timeout_seconds=data.get("stage_timeout_seconds"),
                                              task_timeout_seconds=data.get("task_timeout_seconds"),
                                              background=data.get("background", False))
            if path == "/sessions/delegate-many":
                return 201, sessions.delegate_many(token, data.get("tasks"), upstream=data.get("upstream"),
                                                    topology_revision=data.get("topology_revision"),
                                                    dispatch_policy=data.get("dispatch_policy","atomic"),
                                                    request_id=data.get("request_id"), background=data.get("background", False))
            if path == "/sessions/task-message":
                return 201, sessions.send_task_message(token, data.get("task_id"), data.get("kind"), data.get("text"),
                                                       data.get("request_id"))
            if path == "/sessions/task-updates":
                return 200, sessions.read_task_updates(token, data.get("task_id"), data.get("after", 0))
            if path == "/sessions/task-children":
                snapshot = sessions.snapshot(token, 2**63 - 1, include_tree=True)
                return 200, {key: snapshot[key] for key in (
                    "session_id", "parent_id", "children", "topology_revision", "query_context",
                    "topology", "can_manage_tree", "tree",
                )}
            if path == "/sessions/wait-updates":
                return 200, sessions.wait_task_updates(
                    token, data.get("upstream"), data.get("after", 0), data.get("progress", ""),
                )
            if path == "/sessions/load-skill":
                return 200, sessions.collaboration_skill(token)
            if path == "/sessions/claim":
                return 200, {"task": sessions.claim(token, expected=data.get("expected"),
                                                    include_skill=data.get("include_skill", False),
                                                    connection_id=data.get("connection_id"))}
            if path == "/sessions/claim/wait-dsh":
                return 200, sessions.note_waiting_for_dsh(token)
            if path == "/sessions/pending":
                return 200, sessions.session_pending(token, data.get("native_session_id"))
            if path == "/sessions/dsh-desktop/pending":
                return 200, sessions.dsh_desktop_pending(token, data.get("native_session_id"))
            if path == "/sessions/quota-probe":
                return 200, sessions.request_recovery_probe(token, data.get("session_id"))
            if path == "/sessions/node-control":
                return 200, sessions.node_control(token, data.get("action"), data.get("reason", ""))
            if path == "/sessions/task-control":
                return 200, sessions.task_control(token, data.get("task_id"), data.get("action"),
                                                  data.get("reason", ""), data.get("output", ""),
                                                  seconds=data.get("seconds"), alert_seq=data.get("alert_seq"))
            if path == "/sessions/task-status":
                return 200, sessions.task_status(token, data.get("task_id"), data.get("acknowledge", False))
            if path == "/sessions/batch-status":
                return 200, sessions.batch_status(token, data.get("batch_id"), data.get("acknowledge", False))
            if path == "/sessions/result" and data.get("status") == "suspended":
                return 200, sessions.report_quota(token, data.get("task_id"), data.get("attempt"),
                                                  data.get("stage"), data.get("reset_at"))
            if path == "/sessions/result":
                return 200, sessions.result(token, data.get("task_id"), data.get("attempt"),
                                            data.get("status"), data.get("content"), stage=data.get("stage"))
            if path == "/sessions/result-slot":
                return 200, sessions.result_slot(token, data.get("task_id"), data.get("attempt"), data.get("stage"))
            if path == "/sessions/extension-request":
                return 200, sessions.request_extension(token, data.get("task_id"), data.get("attempt"), data.get("stage"),
                                                       data.get("requested_seconds"), data.get("reason"), data.get("progress", ""))
            if path == "/sessions/extension-decision":
                return 200, sessions.decide_extension(token, data.get("task_id"), data.get("event_seq"),
                                                      data.get("approved_seconds"),
                                                      total_extension_seconds=data.get("total_extension_seconds", 0),
                                                      upstream=data.get("upstream"))
            if path == "/sessions/clarify":
                return 200, sessions.clarify(token, data.get("task_id"), data.get("context"),
                                             upstream=data.get("upstream"), event_seq=data.get("event_seq"))
            return 404, {"error": "接口不存在"}

        def do_GET(self):
            if self.path == "/health" and hasattr(self.server, "health"):
                return self.respond(200, self.server.health)
            url = urlparse(self.path)
            if url.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            if (url.path == "/tree-panel" or url.path.startswith("/tree-panel/")) and hasattr(self.server, "panel"):
                try:
                    return self.panel_get(url)
                except ValueError as exc:
                    return self.respond(400, {"error": str(exc)})
                except PermissionError as exc:
                    return self.respond(403, {"error": str(exc)})
                except CodexError as exc:
                    return self.respond(502, {"error": str(exc)})
            parts = url.path.strip("/").split("/")
            if len(parts) == 2 and parts[0] == "sessions" and parts[1] in ("inbox", "catalog", "tree", "graph"):
                try:
                    token = self.session_token()
                    if parts[1] == "catalog":
                        return self.respond(200, harness.sessions.catalog(token))
                    if parts[1] == "tree":
                        return self.respond(200, harness.sessions.tree(token))
                    if parts[1] == "graph":
                        return self.respond(200, harness.sessions.graph.describe(token))
                    cursor = int(parse_qs(url.query).get("after", ["0"])[0])
                    return self.respond(200, harness.sessions.snapshot(token, cursor))
                except ValueError as exc:
                    return self.respond(400, {"error": str(exc)})
                except PermissionError as exc:
                    return self.respond(403, {"error": str(exc)})
            if parts == ["health"]:
                return self.respond(200, {"status": "ok", "model_backend": harness.model.backend,
                                          "agent_mode": harness.mode,
                                          "configured_communication_topology": harness.communication_topology,
                                          "communication_topology_implemented": True})
            if parts == ["agents"]:
                workflow = harness.graph if harness.communication_topology == "graph" else harness.tree
                return self.respond(200, {"agents": workflow.describe()})
            if len(parts) in (2, 3) and parts[0] == "conversations":
                conversation = harness.store.conversation(parts[1])
                if not conversation:
                    return self.respond(404, {"error": "会话不存在"})
                if len(parts) == 2:
                    return self.respond(200, conversation)
                if parts[2] == "messages":
                    return self.respond(200, {"messages": harness.store.messages(parts[1])})
            self.respond(404, {"error": "接口不存在"})

        def do_POST(self):
            path = urlparse(self.path).path.rstrip("/")
            try:
                if path.startswith("/adapters/v1/"):
                    try:
                        self.panel_guard(write=True)
                        body = self.read_json(path)
                        result = adapter_protocol.dispatch(harness.sessions, self.session_token(),
                                                           path[len("/adapters/v1/"):], body)
                        return self.respond(200, result)
                    except adapter_protocol.ProtocolError as exc:
                        return self.respond(exc.status, {"code": exc.code, "versions": adapter_protocol.VERSIONS})
                    except PermissionError:
                        return self.respond(403, {"code": "access_denied"})
                    except ValueError:
                        return self.respond(400, {"code": "invalid_request"})
                data = self.read_json(path)
                if path.startswith("/tree-panel/api/") and hasattr(self.server, "panel"):
                    return self.respond(*self.panel_post(path, data))
                if path == "/sessions" or path.startswith("/sessions/"):
                    return self.respond(*self.session_post(path, data))
                if path == "/ask":
                    question = data.get("question")
                    if not isinstance(question, str) or not question.strip() or len(question) > 10000:
                        raise ValueError("question 必须为 1 到 10000 字符的非空字符串")
                    if "agents" in data:
                        raise ValueError("当前模式不接受 agents，成员由服务端配置")
                    result = harness.ask(question.strip())
                    return self.respond(504 if result.get("status") == "timeout" else 200, result)
                if path == "/messages":
                    if harness.mode == "multi":
                        return self.respond(409, {"error": "多 agent 问答的消息由 Harness 在内存中交接"})
                    keys = ("conversation_id", "sender", "recipient", "content")
                    if any(not isinstance(data.get(k), str) or not data[k].strip() for k in keys):
                        raise ValueError("conversation_id、sender、recipient、content 均为必填字符串")
                    if not harness.store.conversation(data["conversation_id"]):
                        return self.respond(404, {"error": "会话不存在"})
                    msg = harness.store.send(data["conversation_id"], data["sender"], data["recipient"], "message", data["content"])
                    return self.respond(201, msg)
                self.respond(404, {"error": "接口不存在"})
            except ValueError as exc:
                self.respond(400, {"error": str(exc)})
            except PermissionError as exc:
                self.respond(403, {"error": str(exc)})
            except TopologyChanged as exc:
                self.respond(409, {"error": str(exc), "code": "topology_changed"})
            except DispatchRequestConflict as exc:
                self.respond(409, {"error": str(exc), "code": "request_id_conflict"})
            except SessionConflict as exc:
                self.respond(409, {"error": str(exc)})
            except CodexError as exc:
                self.respond(502, {"error": str(exc)})
            except ModelError as exc:
                logging.exception("Model request failed")
                self.respond(502, {"error": str(exc)})
            except Exception:
                logging.exception("Request failed")
                self.respond(500, {"error": "服务内部错误"})
    return controlled_handler(Handler, harness.store.path)


def main(requested=None, *, external_control=False):
    load_env()
    service.initialize()
    path = database()
    with service.exclusive(service.LOCK):
        service.logging_setup()
        try:
            with service.exclusive(path.with_name(path.name + ".lock")):
                control = run_host(path, requested)
        except Exception:
            logging.exception("Host startup or execution failed")
            raise
    if not external_control and control and control.restart:
        with service.exclusive(HOME / "control.lock"):
            service.start(control.restart.port)


def run_host(path, requested):
    host = "127.0.0.1"
    preferred = configured_port() if requested is None else requested
    model = Model()
    mode = agent_mode_from_environment()
    topology = communication_topology_from_environment()
    revision = storage.prepare(path)
    store = Store(path)
    harness = Harness(store, model, mode, topology)
    try:
        storage.finish(store, revision)
        with HarnessHTTPServer((host, preferred), harness, auto_port=requested is None) as server:
            store.fail_interrupted_conversations()
            harness.sessions.recover_unfinished()
            with service.advertise(server):
                print(f"Agent API listening on http://{host}:{server.server_port} (backend={model.backend}, "
                      f"mode={mode}, configured_topology={topology})", flush=True)
                server.serve_forever()
                return server.RequestHandlerClass.lifecycle
    except KeyboardInterrupt:
        pass
    finally:
        harness.close()


if __name__ == "__main__":
    main()
