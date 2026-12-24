"""Local panel storage and delivery of Tree work to existing Codex threads."""

import json
import logging
import os
import secrets
import sys
from threading import Event, Lock, Thread
from time import monotonic
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from pathlib import Path

from agent_sessions import (GRAPH_SKILL_NAME, GRAPH_SKILL_PATH, HYBRID_SKILL_NAME, HYBRID_SKILL_PATH,
                            SESSION_SKILL_NAME, SESSION_SKILL_PATH)
from .session_topology import topology_of
from tree_node_dsh.state import StateStore
from tree_node_opencode.opencode_api import OpenCodeAPIError, OpenCodeClient, discover_service
from tree_node_opencode.state import StateStore as OpenCodeStateStore

from .codex_rpc import CodexError, CodexRPC
from .dsh_desktop import DshDesktopCatalog
from .external_worker import ExternalWorkerLauncher
from .session_protocol import PanelMember, PanelTreeRoot
from .session_topology import group_routes
from .sessions import SessionConflict, _digest, _text


EXTERNAL_PREFIX = "external:"
DESKTOP_GRACE_SECONDS = 15
DESKTOP_CHECK_SECONDS = 30
PRESENCE_LABELS = {"suspended": "已暂停", "online": "在线", "offline": "离线", "unknown": "未上线"}


class CodexPanel:
    def __init__(self, sessions, project, port, *, rpc=None, state_root=None):
        self.sessions = sessions
        self.project = project
        self.port = port
        self.rpc = rpc or CodexRPC(project)
        self.state_root = state_root or project
        self.external_launcher = ExternalWorkerLauncher(project, port)
        self.external_launcher.directory = self.state_root / "data/tree-node-dsh"
        self.dsh_desktop = DshDesktopCatalog()
        self._threads = {}
        self._status = {}
        self._attached = {}
        self._resumed = {}
        self._unloading = set()
        self._retry_at = {}
        self._wake_checks = {}
        self._desktop_heads = {}
        self._workspace_checked = set()
        self._lock = Lock()
        self._stop = Event()
        self._worker = Thread(target=self._run, daemon=True)

    def start(self):
        if self._worker.ident is None:
            self._worker.start()

    def close(self):
        self._stop.set()
        if self._worker.ident is not None:
            self._worker.join(timeout=3)
        self.rpc.close()

    @staticmethod
    def _card(thread):
        name = (thread.get("name") or "").strip()
        preview = " ".join((thread.get("preview") or "").split())
        if len(preview) > 80:
            preview = preview[:79].rstrip() + "…"
        return {
            "thread_id": thread["id"], "title": name or preview or "未命名对话",
            "has_title": bool(name),
            "cwd": thread.get("cwd"), "updated_at": thread.get("updatedAt"),
            "source": thread.get("source"),
            "status": (thread.get("status") or {}).get("type"),
        }

    def threads(self, cursor=None, search=None):
        params = {"limit": 60, "sortKey": "updated_at", "modelProviders": [],
                  "sourceKinds": ["cli", "vscode", "appServer", "exec"]}
        if cursor:
            params["cursor"] = _text(cursor, "cursor", limit=4096)
        if search:
            params["searchTerm"] = _text(search, "search", limit=160)
        response = self.rpc.call("thread/list", params)
        cards = [self._card(thread) for thread in response["data"] if not thread.get("ephemeral")]
        with self._lock:
            self._threads.update((card["thread_id"], card) for card in cards)
        return {"threads": cards, "next_cursor": response.get("nextCursor")}

    def history(self, harness, search, cursor):
        search = _text(search or "", "search", required=False, limit=160)
        if cursor is not None:
            cursor = _text(cursor, "cursor", limit=4096)
        if harness == "codex":
            page = self.threads(cursor, search)
            return {"sessions": [card | {"native_session_id": card["thread_id"], "workspace": card["cwd"]}
                                 for card in page["threads"]], "next_cursor": page["next_cursor"]}
        if harness == "opencode":
            from tree_node_opencode.history_catalog import OpenCodeHistoryError, list_history

            try:
                return list_history(search, cursor)
            except OpenCodeHistoryError as exc:
                raise CodexError(str(exc)) from exc
        if harness != "dsh":
            raise ValueError("请选择 Codex、DeepSeek 或 OpenCode")
        if cursor is not None and (not cursor.isascii() or not cursor.isdecimal() or len(cursor) > 8):
            raise ValueError("无效的历史会话分页位置")
        return self.dsh_desktop.history(search, int(cursor or 0), 40)

    def _selected_cards(self, ids):
        with self._lock:
            cards = {thread: self._threads.get(thread) for thread in ids}
        for thread, card in cards.items():
            if card is None:
                current = self.rpc.call("thread/read", {"threadId": thread, "includeTurns": False})["thread"]
                if current.get("ephemeral") or current.get("id") != thread:
                    raise ValueError("请选择已保存的 Codex 对话")
                cards[thread] = self._card(current)
        return cards

    def session_titles(self, harness, ids):
        if not 1 <= len(ids) <= 32:
            raise ValueError("一次可查询 1 至 32 条会话标题")
        ids = list(dict.fromkeys(_text(value, "native_session_id", limit=160) for value in ids))
        if harness == "dsh":
            return {card["native_session_id"]: card.get("title") or card["preview"]
                    for card in self.dsh_desktop.list(set(ids), check_writer=False)
                    if card.get("title") or card.get("preview")}
        if harness == "opencode":
            service = discover_service()
            if service is None:
                return {}
            client = OpenCodeClient.from_service(service)
            get_session = lambda native: client.get_session(native, timeout=2)
        elif harness == "codex":
            get_session = lambda native: self.rpc.call("thread/read", {"threadId": native, "includeTurns": False},
                                                       timeout=3)["thread"]
        else:
            raise ValueError("请选择 Codex、DeepSeek 或 OpenCode")
        titles = {}
        for native in ids:
            try:
                info = get_session(native)
            except (CodexError, OpenCodeAPIError) as error:
                if getattr(error, "status", None) == 0:
                    break
                continue
            if info and info.get("id") == native and not info.get("ephemeral"):
                titles[native] = self._card(info)["title"] if harness == "codex" else info.get("title") or "未命名对话"
        return titles

    def _require_operator(self, db, root, operator):
        if not operator and self.sessions.board.active(db, root):
            raise PermissionError("请先使用本机管理密钥解锁 Strict 协作黑板")

    def save_group(self, data, *, operator=False):
        topology = data.get("topology", "tree")
        if topology not in ("tree", "graph", "hybrid"):
            raise ValueError("协作模式必须为 tree、graph 或 hybrid")
        graph = topology != "tree"
        root_key = None if graph else _text(data.get("root_key", data.get("root_thread")), "root_key", limit=128)
        threads = data.get("threads")
        external = data.get("external_session_ids", [])
        if topology == "hybrid" and not {"links", "edges"} <= data.keys():
            raise ValueError("Hybrid 必须提交完整的 links 和 edges")
        raw_links = data.get("links", [])
        raw_edges = data.get("edges", [])
        desktop_root = data.get("desktop_root")
        desktop_children = data.get("desktop_children")
        if "desktop_root" in data and type(desktop_root) is not bool:
            raise ValueError("desktop_root 必须是布尔值")
        if "desktop_children" in data and type(desktop_children) is not bool:
            raise ValueError("desktop_children 必须是布尔值")
        if (not isinstance(threads, list) or not isinstance(external, list)
                or not 1 <= len(threads) + len(external) <= 32
                or any(not isinstance(thread, str) or not thread.strip() or len(thread) > 128
                       or thread.startswith(EXTERNAL_PREFIX) for thread in threads)
                or any(not isinstance(session, str) or not session.strip() or len(session) > 64
                       for session in external)
                or len(set(external)) != len(external)
                or len(set(threads)) != len(threads)):
            raise ValueError("请选择至多 32 个不同的节点，Tree 需指定一个主会话")
        candidates = {*threads, *(EXTERNAL_PREFIX + session for session in external)}
        if not graph and root_key not in candidates:
            raise ValueError("主会话必须属于本组")
        if not isinstance(raw_links, list) or any(
            not isinstance(link, dict) or link.keys() != {"parent_id", "child_id"}
            or not all(isinstance(value, str) and value in candidates for value in link.values())
            for link in raw_links
        ):
            raise ValueError("父子关系的两端都必须是组内对话")
        if not isinstance(raw_edges, list) or any(
            not isinstance(edge, dict) or edge.keys() != {"source_id", "target_id"}
            or not all(isinstance(value, str) and value in candidates for value in edge.values())
            for edge in raw_edges
        ):
            raise ValueError("连接的两端都必须是组内对话")
        manager = data.get("manager")
        if manager is not None and (not graph or not isinstance(manager, str) or manager not in candidates):
            raise ValueError("图管理员必须是已选节点")
        keys = data.get("member_order", [*threads, *(EXTERNAL_PREFIX + session for session in external)])
        if (not isinstance(keys, list) or not all(isinstance(key, str) for key in keys)
                or len(keys) != len(candidates) or set(keys) != candidates):
            raise ValueError("请按顺序列出全部成员，每个节点仅出现一次")
        if graph:
            if desktop_children is None:
                desktop_children = desktop_root if desktop_root is not None else True
            desktop_root = desktop_children
        else:
            keys = [root_key, *(key for key in keys if key != root_key)]
        cards = self._selected_cards(threads)
        template = data.get("template")
        exchange = self.sessions
        with exchange._transaction() as (db, staged):
            members = {}
            for thread in threads:
                registered = db.execute("SELECT session_id FROM codex_tree_sessions WHERE thread_id=?",
                                        (thread,)).fetchone()
                if registered:
                    members[thread] = registered["session_id"]
                    continue
                session, token = uuid4().hex, secrets.token_urlsafe(32)
                db.execute("INSERT INTO agent_sessions VALUES (?,?,?)",
                           (session, self._node_label(db, "codex", thread, cards[thread]["title"][:100]), _digest(token)))
                db.execute("INSERT INTO codex_tree_sessions VALUES (?,?,?)", (thread, session, token))
                members[thread] = session
            for thread, session in members.items():
                self._save_workspace(db, session, cards[thread].get("cwd"))
            codex = set(members.values())
            for session in external:
                if session in codex:
                    raise ValueError("Codex 对话不能重复选为外部节点")
                members[EXTERNAL_PREFIX + session] = session
            roster = [members[key] for key in keys]
            manager_id = members.get(manager)
            root = _text(data.get("group_id") or roster[0], "group_id", limit=64)
            self._require_operator(db, root, operator)
            group = db.execute("SELECT * FROM codex_tree_groups WHERE root_id=?", (root,)).fetchone()
            current = exchange._tree_view(db, root) if group else None
            existing = {node["session_id"] for node in current["members"]} if current else set()
            if current:
                if current["graph_id"] and "topology" not in data:
                    raise SessionConflict("请刷新面板后再编辑 Graph")
                if current["topology"] == "tree" and not graph and root != roster[0]:
                    raise ValueError("本组主会话已固定")
                saved_codex = {row["session_id"] for row in self._members(db, root)}
                if existing - saved_codex and "external_session_ids" not in data:
                    raise ValueError("请刷新面板后编辑包含外部节点的协作组")
                for session in codex - saved_codex:
                    if exchange._session_tree(db, session):
                        raise SessionConflict("新增 Codex 对话已属于另一个协作组")
                    if db.execute("SELECT 1 FROM agent_bindings WHERE active=1 AND (parent_id=? OR child_id=?) LIMIT 1",
                                  (session, session)).fetchone():
                        raise SessionConflict("新增 Codex 对话已有独立绑定，请解除后再接入")
            elif len(threads) + len(external) < 2 or root != roster[0]:
                raise ValueError("Graph 至少需要两个节点" if graph else "新协作组至少需要一个下级节点")
            for session in external:
                if session not in existing:
                    self._check_external_member(db, session, bool(current))
            links = [{field: members[thread] for field, thread in link.items()} for link in raw_links]
            edges = [{field: members[key] for field, key in edge.items()} for edge in raw_edges]
            revision = data.get("revision")
            if group is None:
                if revision is not None:
                    raise SessionConflict("协作组已变更，请重新打开")
                tree = exchange._create_tree(db, staged, roster, template, links, topology=topology,
                                             edges=edges, manager_id=manager_id)
                db.execute("INSERT INTO codex_tree_groups(root_id,enabled,desktop_root,desktop_children) VALUES (?,1,?,?)",
                           (root, bool(desktop_root), bool(desktop_root) if desktop_children is None else desktop_children))
            else:
                if type(revision) is not int or current["revision"] != revision:
                    raise SessionConflict("协作组已更新，请刷新后再保存")
                desired = group_routes(roster, topology, template, links, edges)
                if graph or current["graph_id"]:
                    exchange._expire(db, staged)
                    affected = existing - set(roster) if current["topology"] == topology else existing
                    exchange.require_idle_members(db, affected | (set(roster) - existing))
                else:
                    self._check_tree_removal(db, staged, existing - set(roster))
                if current["graph_id"]:
                    db.executemany("""UPDATE agent_graph_messages SET expires_at=?
                                      WHERE graph_id=? AND recipient_id=? AND acknowledged=0""",
                                   ((exchange._clock(), current["graph_id"], session)
                                    for session in existing - set(roster)))
                db.executemany("INSERT INTO agent_session_tree_members VALUES (?,?,?)",
                               ((session, root, position) for position, session in enumerate(roster)
                                if session not in existing))
                tree = exchange._apply_tree(db, staged, current, template, desired,
                                            topology=topology, manager_id=manager_id)
                db.executemany("DELETE FROM agent_session_tree_members WHERE session_id=? AND root_id=?",
                               ((session, root) for session in existing - set(roster)))
                positions = [(position, session) for position, session in enumerate(roster)]
                db.executemany("UPDATE agent_session_tree_members SET position=? WHERE session_id=?", positions)
                root_changed = desktop_root is not None and desktop_root != bool(group["desktop_root"])
                children_changed = desktop_children is not None and desktop_children != bool(group["desktop_children"])
                owner_changed = root_changed or children_changed
                if owner_changed:
                    if db.execute(
                        """SELECT 1 FROM agent_tasks t JOIN agent_session_tree_members m ON m.session_id=t.child_id
                           JOIN codex_tree_sessions c ON c.session_id=t.child_id
                           WHERE m.root_id=? AND ((m.session_id=? AND ?) OR (m.session_id<>? AND ?))
                             AND t.status IN ('running','overdue','buffered') LIMIT 1""",
                        (root, root, root_changed, root, children_changed),
                    ).fetchone():
                        raise SessionConflict("请等当前 Codex 委托回传后再切换运行位置")
                    db.execute("""UPDATE codex_tree_groups SET desktop_root=coalesce(?,desktop_root),
                                  desktop_children=coalesce(?,desktop_children) WHERE root_id=?""",
                               (desktop_root, desktop_children, root))
                if tree["revision"] == current["revision"] and (
                    owner_changed or roster != [member["session_id"] for member in current["members"]]
                ):
                    db.execute("UPDATE agent_session_trees SET revision=revision+1 WHERE root_id=?", (root,))
                # Graph uses the first roster entry solely as the existing panel's storage key.
                # It may change on removal or when choosing a new root for a return to Tree.
                if root != roster[0]:
                    db.execute("PRAGMA defer_foreign_keys=ON")
                    for table in ("agent_session_trees", "agent_session_tree_members", "codex_tree_groups"):
                        db.execute(f"UPDATE {table} SET root_id=? WHERE root_id=?", (roster[0], root))
                    root = roster[0]
                if existing != set(roster):
                    exchange.board.reconcile(db, root)
                tree = exchange._tree_view(db, root)
            return self._public_group(db, tree)

    @staticmethod
    def _check_external_member(db, session, editing_group):
        row = db.execute(
            """SELECT r.discoverable,c.session_id AS codex,m.root_id FROM agent_session_runtime r
               LEFT JOIN codex_tree_sessions c ON c.session_id=r.session_id
               LEFT JOIN agent_session_tree_members m ON m.session_id=r.session_id
               WHERE r.session_id=?""", (session,),
        ).fetchone()
        if not row or not row["discoverable"] or row["codex"]:
            raise ValueError("外部节点未登记或未开放发现")
        if row["root_id"]:
            raise SessionConflict("外部节点已经属于另一个协作组")
        if editing_group and db.execute(
            "SELECT 1 FROM agent_bindings WHERE active=1 AND (parent_id=? OR child_id=?) LIMIT 1",
            (session, session),
        ).fetchone():
            raise SessionConflict("外部节点已有独立绑定，请解除后再加入协作组")

    def external_sessions(self):
        state_files = self.external_launcher.state_files()
        with self.sessions._transaction() as (db, _):
            rows = db.execute(
                """SELECT s.id AS session_id,s.label,s.token_hash,r.backend,r.model_name,r.workspace,
                          r.native_session_id,r.native_title,r.native_preview,m.root_id,a.instance_id,
                          json_extract(a.manifest,'$.name') AS adapter_name,
                          EXISTS(SELECT 1 FROM adapter_choices choice
                                 WHERE choice.adapter_id=a.adapter_id AND choice.instance_id=a.instance_id
                                 AND choice.native_id=a.native_id) AS catalog_selected,
                          EXISTS(SELECT 1 FROM agent_bindings b WHERE b.active=1
                                 AND (b.parent_id=s.id OR b.child_id=s.id)) AND m.root_id IS NULL AS bound
                   FROM agent_session_runtime r JOIN agent_sessions s ON s.id=r.session_id
                   LEFT JOIN adapter_connections a ON a.session_id=s.id
                   LEFT JOIN codex_tree_sessions c ON c.session_id=s.id
                   LEFT JOIN agent_session_tree_members m ON m.session_id=s.id
                   WHERE r.discoverable=1 AND c.session_id IS NULL ORDER BY s.label,s.id"""
            )
            nodes = []
            for row in rows:
                node = dict(row)
                session = node["session_id"]
                key = (session, node.pop("token_hash"))
                presence = self.sessions._presence(db, session)
                node["presence"] = presence
                if node["backend"] == "deepseek-harness" and presence["status"] != "online":
                    node["launch"] = self.external_launcher.status(session, state_files.get(key))
                nodes.append(node)
            return nodes

    def start_external(self, session):
        session = _text(session, "session_id", limit=64)
        with self.sessions._transaction() as (db, _):
            worker = db.execute(
                """SELECT s.token_hash,r.workspace,r.native_session_id FROM agent_sessions s
                   JOIN agent_session_runtime r ON r.session_id=s.id
                   WHERE s.id=? AND r.discoverable=1 AND r.backend='deepseek-harness'
                     AND NOT EXISTS (SELECT 1 FROM codex_tree_sessions c WHERE c.session_id=s.id)""",
                (session,),
            ).fetchone()
            if worker is None:
                raise ValueError("这个节点不支持从面板启动")
            native = worker["native_session_id"]
            if not any(card["native_session_id"] == native and card.get("available") is not False
                       for card in self.dsh_desktop.list({native} if native else set(), check_writer=False)):
                raise ValueError("请从 DeepSeek 桌面对话接入原会话")
            if self.sessions._presence(db, session)["status"] == "online":
                return {"session_id": session, "status": "online"}
        recipe = self.external_launcher.state_files().get((session, worker["token_hash"]))
        if recipe is None:
            raise ValueError("没有找到原会话适配器的本机状态文件")
        saved = StateStore(recipe[0]).load().get("dsh") or {}
        if saved.get("session_id") != native or saved.get("require_existing_session") is not True:
            raise ValueError("已有适配器未配置为严格恢复原会话")
        status = self.external_launcher.start(session, recipe, worker["workspace"])
        return {"session_id": session, "status": status}

    def dsh_desktop_sessions(self, native_ids=None):
        cards = self.dsh_desktop.list() if native_ids is None else self.dsh_desktop.list({
            _text(native, "native_session_id", limit=160) for native in native_ids
        })
        fields = ("session_id", "root_id", "bound", "presence", "launch")
        known = {}
        for node in self.external_sessions():
            if node["backend"] == "deepseek-harness" and node["native_session_id"]:
                known[node["native_session_id"]] = {key: node.get(key) for key in fields}
        return [card | (known.get(card["native_session_id"]) or {}) for card in cards]

    def prepare_dsh_desktop(self, native):
        native = _text(native, "native_session_id", limit=160)
        card = next((row for row in self.dsh_desktop.list({native}, check_writer=False)
                     if row["native_session_id"] == native), None)
        if card is None:
            raise ValueError("未找到这个 DeepSeek 桌面对话")
        if card.get("available") is False:
            raise ValueError("没有找到唯一匹配的 DeepSeek 原会话文件")
        with self.sessions._transaction() as (db, _):
            existing = db.execute(
                """SELECT session_id,discoverable FROM agent_session_runtime
                   WHERE backend='deepseek-harness' AND native_session_id=? ORDER BY discoverable DESC LIMIT 1""",
                (native,),
            ).fetchone()
            if existing is not None:
                if not existing["discoverable"]:
                    raise SessionConflict("这个 DeepSeek 对话已登记为未公开节点")
                session = existing["session_id"]
                path = self.external_launcher.directory / f"desktop-{session}.json"
                store = StateStore(path)
                state = store.load()
                saved = state.get("dsh") or {}
                if saved.get("session_id") == native and saved.get("require_existing_session") is True:
                    if saved.get("desktop_native") is not True:
                        saved["desktop_native"] = True
                        store.save(state)
                    return {"session_id": session, "desktop_native": True}
                return {"session_id": session}
            session, token = uuid4().hex, secrets.token_urlsafe(32)
            label = self._node_label(db, "dsh", native, (card.get("title") or "DeepSeek 对话 " + native[-8:])[:100])
            db.execute("INSERT INTO agent_sessions VALUES (?,?,?)", (session, label, _digest(token)))
            db.execute(
                """INSERT INTO agent_session_runtime(session_id,backend,discoverable,workspace,native_session_id,
                                                     native_title,native_preview)
                   VALUES (?,'deepseek-harness',1,?,?,?,?)""",
                (session, card["workspace"], native, card.get("title"), card.get("preview") if not card.get("title") else None),
            )
            directory = self.external_launcher.directory.resolve()
            if not directory.is_relative_to(self.external_launcher.project):
                raise ValueError("DeepSeek 状态目录必须位于项目内")
            StateStore(directory / f"desktop-{session}.json").save({
                "tree": {"session_id": session, "token": token, "label": label,
                         "base_url": f"http://127.0.0.1:{self.port}"},
                "dsh": {"session_id": native, "cwd": card["workspace"], "require_existing_session": True,
                        "desktop_native": True},
            })
        return {"session_id": session, "desktop_native": True}

    def prepare_opencode(self, native):
        native = _text(native, "native_session_id", limit=160)
        service = discover_service()
        if service is None:
            raise CodexError("请先启动 OpenCode，再接入原会话。")
        try:
            client = OpenCodeClient.from_service(service)
            card = client.get_session(native)
            if not card or card.get("id") != native:
                raise ValueError("未找到这个 OpenCode 原会话")
            workspace = (card.get("location") or {}).get("directory")
            if not workspace or not Path(workspace).is_absolute() or not Path(workspace).is_dir():
                raise ValueError("OpenCode 原会话的工作目录不可用")
            if not client.tree_plugin_active(workspace):
                raise CodexError("OpenCode 原会话目录还未加载 Tree 用户级适配器。")
        except OpenCodeAPIError as exc:
            if exc.status == 404:
                raise ValueError("未找到这个 OpenCode 原会话") from exc
            raise CodexError("无法连接 OpenCode 本机服务，请刷新后重试。") from exc
        title = str(card.get("title") or "").strip()[:160]
        label = (title or "OpenCode 对话 " + native[-8:])[:100]
        selected = card.get("model") or {}
        model = "/".join(filter(None, [selected.get("providerID"), selected.get("id")]))[:200]
        with self.sessions._transaction() as (db, _):
            existing = db.execute(
                """SELECT session_id,discoverable FROM agent_session_runtime
                   WHERE backend='opencode' AND native_session_id=? ORDER BY discoverable DESC LIMIT 1""",
                (native,),
            ).fetchone()
            if existing is not None:
                if not existing["discoverable"]:
                    raise SessionConflict("这个 OpenCode 原会话已登记为未公开节点")
                return {"session_id": existing["session_id"]}
            session, token = uuid4().hex, secrets.token_urlsafe(32)
            label = self._node_label(db, "opencode", native, label)
            db.execute("INSERT INTO agent_sessions VALUES (?,?,?)", (session, label, _digest(token)))
            db.execute(
                """INSERT INTO agent_session_runtime(session_id,backend,model_name,discoverable,workspace,
                                                     native_session_id,native_title)
                   VALUES (?,'opencode',?,1,?,?,?)""",
                (session, model or None, workspace, native, title),
            )
            directory = self.state_root / "data" / "tree-node-opencode"
            OpenCodeStateStore(directory / f"desktop-{session}.json").save({
                "tree": {"session_id": session, "token": token, "label": label,
                         "base_url": f"http://127.0.0.1:{self.port}"},
                "opencode": {"session_id": native, "workspace": workspace, "title": title},
            })
        return {"session_id": session}

    @staticmethod
    def _node_label(db, harness, native, fallback):
        row = db.execute("SELECT label FROM panel_node_names WHERE harness=? AND native_id=?",
                         (harness, native)).fetchone()
        return row[0] if row else fallback

    def node_names(self):
        with self.sessions._transaction() as (db, _):
            return {f"{h}:{n}": label for h,n,label in db.execute(
                "SELECT harness,native_id,label FROM panel_node_names")}

    def rename_native(self, harness, native, label):
        if harness not in ("codex", "dsh", "opencode"):
            raise ValueError("不支持的客户端")
        native = _text(native, "原会话 ID", limit=160)
        label = _text(label, "节点名称", limit=100)
        with self.sessions._transaction() as (db, _):
            if harness == "codex":
                db.execute("""UPDATE agent_sessions SET label=? WHERE id IN (
                    SELECT session_id FROM codex_tree_sessions WHERE thread_id=?)""", (label, native))
            else:
                backend = "deepseek-harness" if harness == "dsh" else "opencode"
                db.execute("""UPDATE agent_sessions SET label=? WHERE id IN (
                    SELECT session_id FROM agent_session_runtime
                    WHERE backend=? AND native_session_id=? AND discoverable=1)""", (label, backend, native))
            db.execute("INSERT OR REPLACE INTO panel_node_names VALUES (?,?,?)", (harness,native,label))
        return {"label": label}

    def rename_external(self, session, label):
        session = _text(session, "session_id", limit=64)
        label = _text(label, "节点名称", limit=100)
        with self.sessions._transaction() as (db, _):
            renamed = db.execute(
                """UPDATE agent_sessions SET label=? WHERE id=? AND EXISTS (
                     SELECT 1 FROM agent_session_runtime r WHERE r.session_id=agent_sessions.id AND r.discoverable=1
                   ) AND NOT EXISTS (
                     SELECT 1 FROM codex_tree_sessions c WHERE c.session_id=agent_sessions.id
                   )""", (label, session),
            )
            if not renamed.rowcount:
                raise ValueError("未找到可编辑的外部节点")
            db.execute("INSERT OR REPLACE INTO panel_node_names VALUES ('external',?,?)", (session,label))
        return {"session_id": session, "label": label}

    @staticmethod
    def _save_workspace(db, session, cwd):
        if cwd and Path(cwd).is_absolute():
            db.execute("""INSERT INTO agent_session_runtime(session_id,backend,discoverable,workspace)
                          VALUES (?,'codex',0,?) ON CONFLICT(session_id) DO UPDATE SET workspace=excluded.workspace""",
                       (session, str(cwd)))

    def _members(self, db, root):
        return db.execute(
            """SELECT s.* FROM codex_tree_sessions s JOIN agent_session_tree_members m ON m.session_id=s.session_id
               WHERE m.root_id=? ORDER BY m.position""", (root,),
        ).fetchall()

    def _public_group(self, db, tree):
        strict = self.sessions.board.active(db, tree["root_id"]) is not None
        group = db.execute("SELECT enabled,desktop_root,desktop_children FROM codex_tree_groups WHERE root_id=?",
                           (tree["root_id"],)).fetchone()
        members = {row["session_id"]: row["thread_id"] for row in self._members(db, tree["root_id"])}
        with self._lock:
            statuses = dict(self._status)
        nodes = []
        for node in tree["members"]:
            thread = members.get(node["session_id"])
            presence = self.sessions._presence(db, node["session_id"])
            if presence["status"] == "suspended":
                connection = {"state": "已暂停", "pause_reason": presence["reason"]}
            elif thread is None:
                connection = {"state": PRESENCE_LABELS[presence["status"]]}
            else:
                connection = statuses.get(thread, {"state": "未连接"})
            if tree["graph_id"] and not strict:
                work = db.execute(
                    """SELECT status, count(*) AS total FROM agent_tasks WHERE child_id=?
                       AND status IN ('running','overdue','buffered','queued','resumable','waiting_subtask','suspended','taken_over')
                       GROUP BY status""", (node["session_id"],),
                ).fetchall()
                node = node | {"work": {row["status"]: row["total"] for row in work}}
            if "quota_probe" in presence:
                connection = connection | {"quota_probe": presence["quota_probe"]}
            nodes.append(node | {"thread_id": thread, "connection": connection})
        if strict:
            tree = tree | {"strict": True}
        return tree | {"members": nodes, "enabled": bool(group["enabled"]),
                       "desktop_root": bool(group["desktop_root"]), "desktop_children": bool(group["desktop_children"])}

    def groups(self):
        with self.sessions._transaction() as (db, _):
            return [self._public_group(db, self.sessions._tree_view(db, row["root_id"]))
                    for row in db.execute("SELECT root_id FROM codex_tree_groups ORDER BY rowid DESC")]

    def node_config(self, data, *, operator=False):
        """Local panel only. Validate both the selected group and the role revision."""
        root = _text(data.get("root_id"), "root_id", limit=64)
        session = _text(data.get("session_id"), "session_id", limit=64)
        revision = data.get("revision")
        action = data.get("action")
        if type(revision) is not int or action not in ("read", "save"):
            raise ValueError("需要协作组版本和有效操作")
        with self.sessions._transaction() as (db, _):
            self._require_operator(db, root, operator)
            group = self.sessions._session_tree(db, session)
            if (not group or group["root_id"] != root or group["revision"] != revision
                    or not db.execute("SELECT 1 FROM codex_tree_groups WHERE root_id=?", (root,)).fetchone()):
                raise SessionConflict("节点或协作组已变化，请重新载入")
            config = self.sessions._node_config(db, session)
            if action == "save":
                if type(data.get("version")) is not int or data["version"] != config["version"]:
                    raise SessionConflict("节点配置已更新，请关闭并重新打开后再编辑")
                role = _text(data.get("role"), "角色名称", required=False, limit=64)
                prompt = _text(data.get("prompt"), "角色提示词", required=False, limit=4000)
                if bool(role) != bool(prompt):
                    raise ValueError("角色名称和提示词须同时填写，或同时清空")
                if any(c in role for c in "\r\n\0") or "\0" in prompt:
                    raise ValueError("角色名称或提示词含无效字符")
                # An empty row retains its version so a stale tab cannot undo a reset.
                db.execute("""INSERT INTO panel_node_roles(session_id,role,prompt,version)
                    VALUES (?,?,?,1) ON CONFLICT(session_id) DO UPDATE SET
                    role=excluded.role,prompt=excluded.prompt,version=version+1""",
                    (session, role, prompt))
                config = self.sessions._node_config(db, session)
            return dict(session_id=session, **config)

    def resume_node(self, root, session, revision, *, operator=False):
        root = _text(root, "root_id", limit=64)
        session = _text(session, "session_id", limit=64)
        with self.sessions._transaction() as (db, staged):
            self._require_operator(db, root, operator)
            row = db.execute("""SELECT n.automatic FROM agent_suspended_nodes n
                JOIN agent_session_tree_members m ON n.session_id=m.session_id
                JOIN codex_tree_groups g ON g.root_id=m.root_id
                JOIN agent_session_trees t ON t.root_id=g.root_id
                WHERE m.root_id=? AND m.session_id=? AND t.revision=?""", (root, session, revision)).fetchone()
            if not row or row["automatic"]:
                raise SessionConflict("请刷新绑定或等待适配器心跳恢复")
            self.sessions._resume_node(db, staged, session)
            return {"session_id": session, "status": "resumed"}

    def enable(self, root, enabled, *, operator=False):
        root = _text(root, "root_id", limit=64)
        if type(enabled) is not bool:
            raise ValueError("enabled 必须是布尔值")
        with self.sessions._transaction() as (db, _):
            self._require_operator(db, root, operator)
            if not db.execute("UPDATE codex_tree_groups SET enabled=? WHERE root_id=?", (enabled, root)).rowcount:
                raise ValueError("协作组不存在")
            return self._public_group(db, self.sessions._tree_view(db, root))

    def _check_tree_removal(self, db, staged, removed):
        if not removed:
            return
        self.sessions._expire(db, staged)
        for member in removed:
            if db.execute(
                """SELECT 1 FROM agent_tasks WHERE (child_id=? OR parent_id=?) AND
                   (status IN ('waiting_subtask','resumable','extension_requested','needs_clarification','suspended','taken_over')
                    OR (status='queued' AND attempt>0)
                    OR (parent_id=? AND status IN ('running','overdue','buffered'))) LIMIT 1""",
                (member, member, member),
            ).fetchone():
                raise SessionConflict("会话仍有待续跑或待处理的委托，请等回传完成后再移出或解除协作组")

    def unlink(self, root, revision, *, operator=False):
        root = _text(root, "root_id", limit=64)
        with self.sessions._transaction() as (db, staged):
            self._require_operator(db, root, operator)
            if not db.execute("SELECT 1 FROM codex_tree_groups WHERE root_id=?", (root,)).fetchone():
                raise ValueError("协作组不存在")
            tree = self.sessions._tree_view(db, root)
            if type(revision) is not int or tree["revision"] != revision:
                raise SessionConflict("树结构已更新，请刷新后再解除")
            if tree["graph_id"]:
                self.sessions._expire(db, staged)
                self.sessions.require_idle_members(db, (node["session_id"] for node in tree["members"]))
            else:
                self._check_tree_removal(db, staged, {node["session_id"] for node in tree["members"]})
            self.sessions._apply_tree(db, staged, tree, tree["template"], set())
            db.execute("DELETE FROM codex_tree_groups WHERE root_id=?", (root,))
            db.execute("DELETE FROM agent_session_tree_members WHERE root_id=?", (root,))
            db.execute("DELETE FROM agent_session_trees WHERE root_id=?", (root,))
        return {"root_id": root}

    def dispatch(self, data, *, operator=False):
        if data.get("graph_id"):
            sender = PanelMember(_text(data.get("sender_id"), "sender_id", limit=64),
                                 _text(data.get("graph_id"), "graph_id", limit=64), operator)
            if data.get("operation") in ("message", "broadcast"):
                return self.sessions.graph.send(sender, sender.graph_id, data.get("revision"), data.get("request_id"),
                                                data.get("instruction"), peer_id=data.get("peer_id"),
                                                broadcast=data["operation"] == "broadcast", topic_id=data.get("topic_id"))
            if data.get("operation") != "request":
                raise ValueError("请选择协作请求、私信或广播")
            task = {key: data.get(key) for key in
                    ("peer_id", "instruction", "stage_timeout_seconds", "task_timeout_seconds", "read_files", "write_files")}
            task["workspace_access"] = data.get("workspace_access", "write")
            return self.sessions.graph.request(sender, [task], sender.graph_id, data.get("revision"), data.get("request_id"))
        token = PanelTreeRoot(_text(data.get("root_id"), "root_id", limit=64), operator)
        return self.sessions.delegate(token, data.get("child_id"), data.get("instruction"),
                                      workspace_access=data.get("workspace_access", "write"),
                                      read_files=data.get("read_files"), write_files=data.get("write_files"),
                                      topology_revision=data.get("revision"), request_id=data.get("request_id"),
                                      stage_timeout_seconds=data.get("stage_timeout_seconds"),
                                      task_timeout_seconds=data.get("task_timeout_seconds"))

    def send_to_root(self, data, *, operator=False):
        return self.queue_user_message(data | {"session_id": data.get("root_id")}, use_skill=True, operator=operator)

    def queue_user_message(self, data, *, use_skill=False, operator=False):
        root = _text(data.get("root_id"), "root_id", limit=64)
        session = _text(data.get("session_id"), "session_id", limit=64)
        instruction = _text(data.get("instruction"), "instruction")
        with self.sessions._connect() as db:
            self._require_operator(db, root, operator)
            member = db.execute(
                """SELECT s.thread_id,t.graph_id,t.revision,CASE WHEN s.session_id=g.root_id THEN g.desktop_root
                                           ELSE g.desktop_children END AS desktop FROM codex_tree_groups g
                   JOIN agent_session_trees t ON t.root_id=g.root_id
                   JOIN agent_session_tree_members m ON m.root_id=g.root_id
                   JOIN codex_tree_sessions s ON s.session_id=m.session_id
                   WHERE g.root_id=? AND g.enabled=1 AND s.session_id=?""", (root, session),
            ).fetchone()
        if member is None:
            raise ValueError("请选择已开启 Codex 接入的组内 Codex 会话")
        if (data.get("graph_id") != member["graph_id"] or
                ("revision" in data and data["revision"] != member["revision"])):
            raise SessionConflict("协作组已变更，请重新载入后再发消息")
        thread = member["thread_id"]
        if member["desktop"] and self._resumed.get(thread) == self.rpc.generation:
            raise SessionConflict("正在将原会话交回桌面端，请等面板释放写入权")
        request = _text(data.get("request_id"), "request_id", limit=64)
        message_id = str(uuid5(NAMESPACE_URL, f"tree-panel/user/{session}/{request}"))
        items = self._skill_input(instruction, graph=member["graph_id"]) if use_skill else [
            {"type": "text", "text": instruction}]
        queued = self._enqueue(thread, message_id, items)
        return {"status": "queued", "submission_id": queued["id"]}

    def _enqueue(self, thread, message_id, items):
        return self.rpc.call("thread/queue/add", {
            "threadId": thread,
            "clientUserMessageId": message_id,
            "input": items,
        })["queuedSubmission"]

    @staticmethod
    def _skill_input(instruction, *, graph=False):
        name, path = (GRAPH_SKILL_NAME, GRAPH_SKILL_PATH) if graph else (SESSION_SKILL_NAME, SESSION_SKILL_PATH)
        if isinstance(graph, str) and topology_of(graph) == "hybrid":
            name, path = HYBRID_SKILL_NAME, HYBRID_SKILL_PATH
        return [
            {"type": "text", "text": f"${name} {instruction}"},
            {"type": "skill", "name": name, "path": str(path)},
        ]

    def tasks(self, root, *, operator=False):
        root = _text(root, "root_id", limit=64)
        with self.sessions._transaction() as (db, staged):
            group = db.execute("""SELECT t.graph_id FROM codex_tree_groups g
                                  JOIN agent_session_trees t ON t.root_id=g.root_id WHERE g.root_id=?""",
                               (root,)).fetchone()
            if not group:
                raise ValueError("协作组不存在")
            if not operator and self.sessions.board.active(db, root):
                return []
            self.sessions._expire(db, staged)
            if group["graph_id"]:
                rows = db.execute(
                    """SELECT t.*,s.label AS child_label,p.label AS parent_label,sub.upstream_id
                       FROM agent_tasks t JOIN agent_bindings b ON t.binding_id=b.id
                       JOIN agent_sessions s ON s.id=t.child_id JOIN agent_sessions p ON p.id=t.parent_id
                       LEFT JOIN agent_subtasks sub ON sub.task_id=t.id
                       WHERE b.graph_id=? AND (? OR NOT EXISTS (SELECT 1 FROM board_tasks bt WHERE bt.task_id=t.id))
                       ORDER BY t.created_at DESC,t.rowid DESC LIMIT 50""",
                    (group["graph_id"], operator),
                ).fetchall()
                return [
                    self.sessions._task_view(db, row["parent_id"], row, False, staged)
                    | {key: row[key] for key in ("parent_label", "child_label", "upstream_id")} for row in rows
                ]
            rows = db.execute(
                """SELECT t.*,s.label AS child_label FROM agent_tasks t JOIN agent_sessions s ON s.id=t.child_id
                   WHERE t.parent_id=? AND t.topic_id IS NULL
                     AND (? OR NOT EXISTS (SELECT 1 FROM board_tasks bt WHERE bt.task_id=t.id))
                   ORDER BY t.created_at DESC,t.rowid DESC LIMIT 25""", (root, operator),
            ).fetchall()
            return [
                self.sessions._task_view(db, root, row, False, staged) | {"child_label": row["child_label"]}
                for row in rows
            ]

    def _task_sender(self, data, operator):
        with self.sessions._connect() as db:
            if data.get("graph_id"):
                row = db.execute(
                    """SELECT t.parent_id FROM agent_tasks t JOIN agent_bindings b ON t.binding_id=b.id
                       JOIN agent_session_trees g ON g.graph_id=b.graph_id
                       WHERE t.id=? AND g.root_id=? AND g.graph_id=?""",
                    (data.get("task_id"), data.get("root_id"), data["graph_id"]),
                ).fetchone()
                if not row:
                    raise PermissionError("该任务不属于当前图")
                return PanelMember(row["parent_id"], data["graph_id"], operator)
            return PanelTreeRoot(_text(data.get("root_id"), "root_id", limit=64), operator)

    def graph_activity(self, root, *, operator=False):
        with self.sessions._connect() as db:
            rows = db.execute(
                """SELECT m.message_id,m.sender_id,m.recipient_id,m.topic_id,e.created_at,m.acknowledged,m.expires_at,m.seq
                   FROM agent_session_trees t JOIN codex_tree_groups g ON g.root_id=t.root_id
                   JOIN agent_graph_messages m ON t.graph_id=m.graph_id
                   JOIN agent_session_events e ON e.seq=m.seq WHERE g.root_id=?
                   AND (? OR NOT EXISTS (SELECT 1 FROM board_delivery d WHERE d.seq=m.seq))
                   ORDER BY m.seq DESC LIMIT 32""",
                (root, operator),
            ).fetchall()
            now = self.sessions._clock()
            return [{"sender_id": row["sender_id"], "recipient_id": row["recipient_id"],
                     "message_id": row["message_id"], "topic_id": row["topic_id"], "created_at": row["created_at"],
                     "status": "acknowledged" if row["acknowledged"] else
                               "expired" if row["expires_at"] <= now or row["seq"] <= self.sessions._inbox_baseline
                               else "queued"} for row in rows]

    def grant_time(self, data, *, operator=False):
        return self.sessions.task_control(self._task_sender(data, operator), data.get("task_id"), "extend",
                                          seconds=data.get("seconds"), alert_seq=data.get("alert_seq"))

    def acknowledge(self, data, *, operator=False):
        token = self._task_sender(data, operator)
        return self.sessions.task_status(token, data.get("task_id"), acknowledge=True)

    def clarify(self, data, *, operator=False):
        token = self._task_sender(data, operator)
        return self.sessions.clarify(token, data.get("task_id"), data.get("context"),
                                     event_seq=data.get("event_seq"))

    def decide_extension(self, data, *, operator=False):
        token = self._task_sender(data, operator)
        return self.sessions.decide_extension(token, data.get("task_id"), data.get("event_seq"),
                                              data.get("approved_seconds"),
                                              total_extension_seconds=data.get("total_extension_seconds", 0))

    def _set_status(self, thread, state, error=None):
        with self._lock:
            self._status[thread] = {"state": state, "error": error}

    def _attach(self, member):
        thread = member["thread_id"]
        if self._attached.get(thread) == self.rpc.generation:
            return True
        if self._retry_at.get(thread, 0) > monotonic():
            return False
        self._set_status(thread, "连接中")
        try:
            settings = {"command": sys.executable, "args": [
                str(self.project / "agent_mcp.py"), "--port", str(self.port), "--harness", "codex"],
                "env": {"AGENT_MCP_SESSION_TOKEN": member["token"]}, "default_tools_approval_mode": "writes",
                "tools": {name: {"approval_mode": "approve"}
                          for name in ("claim_task", "return_task", "delegate", "delegate_many",
                                       "send_task_message", "read_task_updates", "wait_task_updates")}}
            self.rpc.call("thread/resume", {
                "threadId": thread, "excludeTurns": True,
                "config": {"mcp_servers.tree_sessions": settings,
                           "mcp_servers.tree_desktop": {"command": sys.executable, "enabled": False}},
            }, timeout=25)
            self._resumed[thread] = self.rpc.generation
            self._unloading.discard(thread)
            identity = self.rpc.call("mcpServer/tool/call", {
                "threadId": thread, "server": "tree_sessions", "tool": "get_tree", "arguments": {},
            })
            if identity.get("structuredContent", {}).get("session_id") != member["session_id"]:
                raise CodexError("原对话未连接到它自己的 Tree 身份")
        except CodexError as exc:
            self._retry_at[thread] = monotonic() + 10
            self._set_status(thread, "连接失败", str(exc).replace(member["token"], "[凭据]"))
            return False
        with self._lock:
            self._attached[thread] = self.rpc.generation
        self._set_status(thread, "已连接")
        return True

    def _leave_to_desktop(self, thread):
        if self._resumed.get(thread) == self.rpc.generation:
            try:
                status = self.rpc.call("thread/read", {"threadId": thread, "includeTurns": False})["thread"]["status"]
                if status["type"] != "notLoaded":
                    if status["type"] == "active":
                        self._set_status(thread, "等待面板回合结束")
                        return False
                    if thread not in self._unloading:
                        self.rpc.call("thread/unsubscribe", {"threadId": thread})
                        self._unloading.add(thread)
                        with self._lock:
                            self._attached.pop(thread, None)
                    self._set_status(thread, "等待面板释放写入权")
                    return False
            except CodexError as exc:
                self._set_status(thread, "需要检查", str(exc))
                return False
        self._resumed.pop(thread, None)
        self._unloading.discard(thread)
        self._retry_at.pop(thread, None)
        with self._lock:
            self._attached.pop(thread, None)
        return True

    def _next_task(self, session):
        with self.sessions._transaction() as (db, staged):
            self.sessions._expire(db, staged)
            if not db.execute(
                """SELECT 1 FROM agent_session_tree_members m JOIN codex_tree_groups g ON g.root_id=m.root_id
                   WHERE m.session_id=? AND g.enabled=1""", (session,),
            ).fetchone():
                return None
            return self.sessions._pending_stage(db, session)

    @staticmethod
    def _wake_table(key):
        if key[0].startswith("mail-"):
            return "message_native_wakes"
        return "board_native_wakes" if key[0].startswith("board-") else "codex_tree_wakes"

    def _wake_row(self, expected):
        key = tuple(expected[field] for field in ("task_id", "attempt", "stage"))
        with self.sessions._connect() as db:
            row = db.execute(f"SELECT * FROM {self._wake_table(key)} WHERE (task_id,attempt,stage)=(?,?,?)", key).fetchone()
        return key, dict(row) if row else None

    def _reserve_wake(self, key):
        with self.sessions._transaction() as (db, _):
            db.execute(f"INSERT OR IGNORE INTO {self._wake_table(key)}(task_id,attempt,stage) VALUES (?,?,?)", key)

    def _record_wake(self, key, *, submission=None, turn=None, error=None):
        with self.sessions._transaction() as (db, _):
            db.execute(
                f"""UPDATE {self._wake_table(key)} SET submission_id=coalesce(?,submission_id),
                   turn_id=coalesce(?,turn_id),error=? WHERE (task_id,attempt,stage)=(?,?,?)""",
                (submission, turn, error, *key),
            )

    @staticmethod
    def _wake_id(key, generation):
        suffix = f"/retry/{generation}" if generation else ""
        return str(uuid5(NAMESPACE_URL, "tree-panel/" + "/".join(map(str, key)) + suffix))

    @staticmethod
    def _quota_turn(info, record, message_id):
        for turn in reversed(info.get("turns") or []):
            if not isinstance(turn, dict) or turn.get("status") != "failed":
                continue
            error = turn.get("error") or {}
            code = error.get("codexErrorInfo") if isinstance(error, dict) else None
            if code != "usageLimitExceeded" and not any(
                    phrase in str(error).lower() for phrase in ("hit your usage limit", "usage limit exceeded")):
                continue
            if record["turn_id"]:
                if record["turn_id"] == turn.get("id"):
                    return True
            elif any(item.get("type") == "userMessage" and message_id in str(item.get("content"))
                     for item in turn.get("items") or [] if isinstance(item, dict)):
                return True
        return False

    @staticmethod
    def _ended_wake(info, record, message_id):
        # A task may have been claimed in a desktop turn for which queue/add
        # gave us only the wake UUID. Never infer failure from an idle thread.
        for turn in reversed(info.get("turns") or []):
            if not isinstance(turn, dict):
                continue
            if record["turn_id"]:
                matches = turn.get("id") == record["turn_id"]
            else:
                matches = any(
                    isinstance(item, dict) and item.get("type") == "userMessage"
                    and any(isinstance(part, dict) and part.get("type") == "text"
                            and (part.get("text") or "").rstrip().endswith("唤醒编号 " + message_id)
                            for part in item.get("content") or [])
                    for item in turn.get("items") or [])
            if matches:
                # A second App Server reconstructs a still-live desktop turn
                # as "interrupted" while an MCP approval is pending. Only a
                # terminal timestamp (or a concrete native failure) is proof.
                if turn.get("completedAt") is None and not (
                        turn.get("status") == "failed" and turn.get("error")):
                    return None
                return turn.get("status")
        return None

    def _check_running_turn(self, member):
        thread = member["thread_id"]
        now = self.sessions._clock()
        if self._wake_checks.get(thread, (None, 0))[1] > now:
            return
        with self.sessions._connect() as db:
            row = db.execute("""SELECT w.* FROM codex_tree_wakes w JOIN agent_tasks t
                ON (w.task_id,w.attempt,w.stage)=(t.id,t.attempt,t.stage)
                WHERE t.child_id=? AND t.status IN ('running','overdue')""", (member["session_id"],)).fetchone()
        if not row:
            return
        expected = {k: row[k] for k in ("task_id", "attempt", "stage")}
        message_id = self._wake_id(tuple(expected.values()), row["generation"])
        self._wake_checks[thread] = (message_id, now + 10)
        try:
            info = self.rpc.call("thread/read", {"threadId": thread, "includeTurns": True})["thread"]
            if self._quota_turn(info, row, message_id):
                self.sessions.report_quota(member["token"], **expected)
                self._set_status(thread, "已暂停", "模型使用额度耗尽")
                return
            outcome = self._ended_wake(info, row, message_id)
            if outcome in ("failed", "interrupted"):
                # A finished read-only leaf can release its slot. A writer or a
                # coordinator with downstream work requires explicit recovery.
                self.sessions.native_turn_ended(member["token"], **expected, outcome=outcome)
        except (CodexError, SessionConflict):
            return  # Thread unavailable or the stage has already finished.

    def _retry_finished_wake(self, thread, expected, record, message_id):
        # Queue disappearance alone does not prove that the original turn finished.
        if self._wake_checks.get(thread, (None, 0))[0] == message_id and (
                self._wake_checks[thread][1] > self.sessions._clock()):
            return False
        self._wake_checks[thread] = (message_id, self.sessions._clock() + 10)
        info = self.rpc.call("thread/read", {"threadId": thread, "includeTurns": True})["thread"]
        quota_retry = record["error"] == "usage_limit_exceeded"
        if not expected["task_id"].startswith("board-") and not quota_retry and not expected["task_id"].startswith("mail-") and self._quota_turn(info, record, message_id):
            with self.sessions._connect() as db:
                row = db.execute("SELECT token FROM codex_tree_sessions WHERE thread_id=?", (thread,)).fetchone()
            if row:
                try:
                    self.sessions.report_quota(row[0], **expected)
                    self._set_status(thread, "已暂停", "模型使用额度耗尽")
                except SessionConflict:
                    pass
            return False
        if info.get("status", {}).get("type") != "idle":
            return False
        found = any(
            turn.get("status") in ("completed", "failed", "interrupted") and (
                (record["turn_id"] and turn.get("id") == record["turn_id"])
                or any(isinstance(item, dict) and item.get("type") == "userMessage" and
                       any(isinstance(part, dict) and part.get("type") == "text"
                           and message_id in (part.get("text") or "")
                           for part in item.get("content") or []) for item in turn.get("items") or [])
            ) for turn in info.get("turns") or [] if isinstance(turn, dict)
        )
        if not quota_retry and (not found or record["generation"] >= 2):
            reason = "已补唤醒两次仍未领取" if found else "无法确认领取回合是否结束"
            self._set_status(thread, "需要检查", reason + "，请在原对话检查待办委托")
            return False
        with self.sessions._transaction() as (db, staged):
            self.sessions._expire(db, staged)
            member = db.execute(
                """SELECT s.session_id FROM codex_tree_sessions s JOIN agent_session_tree_members m
                   ON m.session_id=s.session_id JOIN codex_tree_groups g ON g.root_id=m.root_id
                   WHERE s.thread_id=? AND g.enabled=1""", (thread,),
            ).fetchone()
            if not member or self.sessions._pending_stage(db, member[0]) != expected:
                return False
            return bool(db.execute(
                f"""UPDATE {self._wake_table((expected["task_id"],))} SET generation=generation+1,submission_id=NULL,turn_id=NULL,error=NULL
                   WHERE task_id=? AND attempt=? AND stage=? AND generation=? AND submission_id=?""",
                (expected["task_id"], expected["attempt"], expected["stage"], record["generation"],
                 record["submission_id"]),
            ).rowcount)

    @staticmethod
    def _open_desktop_thread(thread):
        # Only pass canonical local Codex IDs to the Windows protocol handler.
        if str(UUID(thread)) != thread.lower():
            raise ValueError("无效的 Codex 对话 ID")
        if not hasattr(os, "startfile") or os.getenv("AGENT_CODEX_DESKTOP_ACTIVATE", "1") == "0":
            raise OSError("未启用桌面自动打开")
        os.startfile(f"codex://threads/{thread}")

    def _desktop_head(self, thread, expected, key, record, submission):
        """Nudge a cold desktop once. Only the owning desktop consumes its queue."""
        now = self.sessions._clock()
        previous, due = self._desktop_heads.get(thread, (None, 0))
        if previous != submission:
            self._desktop_heads[thread] = (submission, now + DESKTOP_GRACE_SECONDS)
            return
        if now < due:
            return
        if record["activated_submission"] == submission:
            self._set_status(thread, "等待桌面领取", "请在 Codex 桌面端打开此对话并检查队首消息")
            return
        self._desktop_heads[thread] = (submission, now + DESKTOP_GRACE_SECONDS)
        status = self.rpc.call("thread/read", {"threadId": thread, "includeTurns": False})["thread"]["status"]
        if status["type"] not in ("idle", "notLoaded"):
            self._set_status(thread, "等待原回合结束")
            return
        # The desktop can drain the queue while thread/read is in flight.
        head = self.rpc.call("thread/queue/list", {"threadId": thread, "limit": 1})["data"]
        if not head or head[0]["id"] != submission:
            self._desktop_heads.pop(thread, None)
            return
        with self.sessions._transaction() as (db, staged):
            self.sessions._expire(db, staged)
            member = db.execute("""SELECT s.session_id FROM codex_tree_sessions s
                JOIN agent_session_tree_members m ON m.session_id=s.session_id
                JOIN codex_tree_groups g ON g.root_id=m.root_id
                WHERE s.thread_id=? AND g.enabled=1 AND
                CASE WHEN s.session_id=g.root_id THEN g.desktop_root ELSE g.desktop_children END""",
                (thread,)).fetchone()
            if not member or self.sessions._pending_stage(db, member[0]) != expected:
                return
            if not db.execute(f"""UPDATE {self._wake_table(key)} SET activated_submission=?
                WHERE (task_id,attempt,stage)=(?,?,?) AND submission_id=?
                  AND activated_submission IS NOT ?""", (submission, *key, submission, submission)).rowcount:
                return
        try:
            self._open_desktop_thread(thread)
        except (OSError, ValueError) as exc:
            self._set_status(thread, "等待桌面领取", f"{exc}，请手动打开原会话")
        else:
            self._desktop_heads[thread] = (submission, now + DESKTOP_CHECK_SECONDS)
            self._set_status(thread, "已请求打开原会话")

    def _cleanup_board_queue(self, thread):
        """Only remove our own unchanged, obsolete queue items. Never consume a user turn."""
        with self.sessions._connect() as db:
            receipts=db.execute("SELECT * FROM board_queue_receipts WHERE thread=?", (thread,)).fetchall()
            stale=[]
            for row in receipts:
                wake=db.execute("SELECT * FROM board_wakes WHERE id=? AND recipient=?",
                                (row["task_id"],row["recipient"])).fetchone()
                run=self.sessions.board.for_member(db,row["recipient"])
                if (not wake or wake["taken"] is not None or not run or run["id"]!=wake["run_id"]
                        or not self.sessions.board.relevant(db,run,row["recipient"],wake)):
                    stale.append(row)
        if not stale:
            return
        try:
            params = {"threadId": thread, "limit": 50}
            pending = {}
            visited = set()
            wanted = {row["submission"] for row in stale}
            while True:
                page = self.rpc.call("thread/queue/list", params)
                pending.update((i["id"], i) for i in page["data"] if i["id"] in wanted)
                cursor = page.get("nextCursor")
                if not cursor or wanted == pending.keys():
                    break
                if cursor in visited:
                    return  # Incomplete listing. Keep receipts for the next cycle.
                visited.add(cursor)
                params = {**params, "cursor": cursor}
            for row in stale:
                item=pending.get(row["submission"])
                if (item and item.get("clientUserMessageId")==row["client_id"]
                        and self._queue_fingerprint(item.get("input"))==row["prompt"]):
                    self.rpc.call("thread/queue/delete",{"threadId":thread,"queuedSubmissionId":row["submission"]})
                with self.sessions._transaction() as (db,_):
                    db.execute("DELETE FROM board_queue_receipts WHERE thread=? AND submission=?",
                               (thread,row["submission"]))
        except CodexError as exc:
            logging.warning("Codex board queue cleanup will retry: %s",exc)

    @staticmethod
    def _queue_fingerprint(items):
        # App Server can normalize empty text_elements on round-trip.
        return _digest(json.dumps([{k:v for k,v in item.items() if v is not None and v!=[]}
                                   for item in items or []],sort_keys=True))

    def _deliver(self, thread, expected, *, desktop=False, graph=False):
        key, record = self._wake_row(expected)
        generation = record["generation"] if record else 0
        message_id = self._wake_id(key, generation)
        try:
            page = self.rpc.call("thread/queue/list", {"threadId": thread, "limit": 50})
            queue = page["data"]
            queued = next((item for item in queue if item["clientUserMessageId"] == message_id), None)
            if queued is None and record:
                if not record["submission_id"]:
                    self._set_status(thread, "需要检查", record["error"] or "领取消息的送达状态未知")
                    return
                if page.get("nextCursor") or not self._retry_finished_wake(thread, expected, record, message_id):
                    return
                message_id = self._wake_id(key, generation + 1)
            elif queued and record and desktop and record["submission_id"] == queued["id"]:
                if queue[0]["id"] == queued["id"]:
                    self._desktop_head(thread, expected, key, record, queued["id"])
                else:
                    self._desktop_heads.pop(thread, None)
                    self._set_status(thread, "等待前序消息")
                return
            elif queued and record and record["turn_id"]:
                return
            if queued is None:
                mode = topology_of(graph).title() if isinstance(graph, str) else ("Graph" if graph else "Tree")
                instruction = (f"这是已启用的 {mode} 自动领取回合。"
                               "使用当前会话提供的 MCP（tree_desktop 或 tree_sessions）。"
                               f"调用 claim_task，expected={json.dumps(expected, ensure_ascii=False)}。"
                               "按 Skill 执行。graph_mail_pending 为真先读取并确认 read_graph_messages。完成时调用 return_task。"
                               "仍在等消息且当前无独立工作时，可以调用 wait_task_updates 交回本阶段。"
                               f"若没有该任务，结束本轮。唤醒编号 {message_id}")
                if key[0].startswith("board-"):
                    instruction = (f"{mode} 黑板提醒，调用 claim_task，expected={json.dumps(expected)}。"
                                   "为空则结束。按共享 Skill 处理 notifications，先读 board_overview。"
                                   f"本轮没有委托，禁止 return_task。唤醒编号 {message_id}")
                if key[0].startswith("mail-"):
                    instruction = (f"{mode} 消息提醒，调用 claim_task，expected={json.dumps(expected)}。"
                                   "空则结束。按 notifications 读取并确认收件箱或任务更新，按需回复。"
                                   f"本轮没有委托，禁止 return_task。唤醒编号 {message_id}")
                self._reserve_wake(key)
                items=self._skill_input(instruction, graph=graph)
                queued = self._enqueue(thread, message_id, items)
                if desktop and key[0].startswith("board-"):
                    with self.sessions._transaction() as (db,_):
                        db.execute("""INSERT OR IGNORE INTO board_queue_receipts
                            SELECT ?,?,session_id,?,?,? FROM codex_tree_sessions WHERE thread_id=?""",
                            (thread,key[0],queued["id"],message_id,self._queue_fingerprint(items),thread))
                if not desktop:
                    self._record_wake(key, submission=queued["id"])
            if desktop:
                self._record_wake(key, submission=queued["id"])
                if not queue or queue[0]["id"] == queued["id"]:
                    self._desktop_heads[thread] = (queued["id"], self.sessions._clock() + DESKTOP_GRACE_SECONDS)
                self._set_status(thread, "已投递到原会话队列")
                return
            if not queue or not any(item["id"] == queued["id"] for item in queue):
                queue = self.rpc.call("thread/queue/list", {"threadId": thread, "limit": 50})["data"]
            if queue and queue[0]["id"] == queued["id"]:
                status = self.rpc.call("thread/read", {"threadId": thread, "includeTurns": False})["thread"]["status"]
                if status["type"] == "idle":
                    reply = self.rpc.call("thread/queue/start", {
                        "threadId": thread, "queuedSubmissionId": queued["id"],
                    })
                    self._record_wake(key, submission=queued["id"], turn=reply["turn"]["id"])
                    self._set_status(thread, "处理中")
                else:
                    self._set_status(thread, "等待原回合结束")
        except CodexError as exc:
            self._record_wake(key, error=str(exc))
            self._set_status(thread, "需要检查", str(exc))

    def _read_quota(self):
        try:
            return self.rpc.call("account/rateLimits/read", {}, timeout=3)
        except (CodexError, OSError, TimeoutError):
            return None

    def _cycle(self):
        self.sessions.probe_quotas(self._read_quota)
        with self.sessions._connect() as db:
            roots = db.execute("""SELECT g.*,t.graph_id FROM codex_tree_groups g
                                  JOIN agent_session_trees t ON t.root_id=g.root_id""").fetchall()
            groups = [(row, self._members(db, row["root_id"])) for row in roots]
        assigned = {member["thread_id"] for _, members in groups for member in members}
        for thread in self._resumed.keys() - assigned:
            if self._stop.is_set():
                return
            if self._leave_to_desktop(thread):
                with self._lock:
                    self._status.pop(thread, None)
        for group, members in groups:
            for member in members:
                if self._stop.is_set():
                    return
                thread = member["thread_id"]
                # Backfill groups saved before workspace-aware scheduling. Never hold the
                # exchange lock across an App Server round trip.
                if group["enabled"] and thread not in self._workspace_checked:
                    try:
                        info = self.rpc.call("thread/read", {"threadId": thread, "includeTurns": False})["thread"]
                        if info.get("id") == thread:
                            with self.sessions._transaction() as (db, _):
                                self._save_workspace(db, member["session_id"], info.get("cwd"))
                            self._workspace_checked.add(thread)
                    except CodexError as exc:
                        self._set_status(thread, "需要检查", str(exc))
                        continue
                if group["enabled"]:
                    self._check_running_turn(member)
                desktop = group["desktop_root"] if member["session_id"] == group["root_id"] else group["desktop_children"]
                if desktop:
                    self._cleanup_board_queue(thread)
                    if self._leave_to_desktop(thread):
                        expected = self._next_task(member["session_id"]) if group["enabled"] else None
                        if (expected and expected["task_id"].startswith("board-")
                                and self.sessions.listening(member["session_id"])):
                            self._set_status(thread,"当前回合监听中")
                        elif expected:
                            self._deliver(thread, expected, desktop=True, graph=group["graph_id"])
                        else:
                            self._desktop_heads.pop(thread, None)
                            self._set_status(thread, "桌面端运行")
                elif group["enabled"] and self._attach(member):
                    expected = self._next_task(member["session_id"])
                    if expected:
                        self._deliver(member["thread_id"], expected, graph=group["graph_id"])
                    else:
                        with self._lock:
                            waiting = self._status.get(thread, {}).get("state") in ("处理中", "等待原回合结束")
                        if waiting:
                            try:
                                info = self.rpc.call("thread/read", {"threadId": thread, "includeTurns": False})
                                if info["thread"]["status"]["type"] == "idle":
                                    self._set_status(thread, "已连接")
                            except CodexError as exc:
                                self._set_status(thread, "需要检查", str(exc))

    def _run(self):
        while not self._stop.is_set():
            try:
                self._cycle()
            except Exception:
                logging.exception("Tree panel worker failed")
            self._stop.wait(1)
