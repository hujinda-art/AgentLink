"""Revision-scoped routing, approvals and restricted exchange turns."""
import json
from uuid import uuid4

from .session_protocol import SessionConflict, _text, _digest
from .session_topology import group_routes
from .board_wake import BoardWake


def descendants(tree, root):
    if not root or tree["topology"] == "graph":
        return set()
    found = {root}
    for _ in tree["members"]:
        found.update(e["child_id"] for e in tree["links"] if e["parent_id"] in found)
    return found


class BoardPolicy(BoardWake):
    @staticmethod
    def init_policy(db):
        BoardWake.init_wakes(db)
        columns = {r["name"] for r in db.execute("PRAGMA table_info(board_runs)")}
        for name, kind in (("workspace_id", "TEXT"), ("policy_revision", "INTEGER NOT NULL DEFAULT 1"),
                           ("council_root", "TEXT"), ("roster", "TEXT")):
            if name not in columns:
                db.execute(f"ALTER TABLE board_runs ADD COLUMN {name} {kind}")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS board_change_scopes(id TEXT PRIMARY KEY, snapshot TEXT);
            CREATE TABLE IF NOT EXISTS board_waits(task TEXT PRIMARY KEY, actor TEXT, until REAL);
            DROP TRIGGER IF EXISTS board_rotate;
            CREATE TABLE IF NOT EXISTS board_spaces(root TEXT PRIMARY KEY,id TEXT UNIQUE);
            CREATE TRIGGER IF NOT EXISTS space_move AFTER UPDATE OF root_id ON agent_session_trees
            BEGIN UPDATE board_spaces SET root=NEW.root_id WHERE root=OLD.root_id; END;
            CREATE TRIGGER IF NOT EXISTS space_close AFTER DELETE ON agent_session_trees
            BEGIN DELETE FROM board_spaces WHERE root=OLD.root_id; END;
            CREATE TRIGGER IF NOT EXISTS board_sync AFTER UPDATE OF revision ON agent_session_trees
            BEGIN
                UPDATE board_runs SET revision=NEW.revision WHERE root_id=OLD.root_id AND closed=0;
            END;
            CREATE TABLE IF NOT EXISTS board_permissions(
                run_id TEXT, binding TEXT, access TEXT NOT NULL, PRIMARY KEY(run_id,binding));
            CREATE TABLE IF NOT EXISTS board_changes(
                id TEXT PRIMARY KEY, run_id TEXT, requester TEXT, request_id TEXT, fingerprint TEXT,
                target TEXT, kind TEXT, purpose TEXT, revision INTEGER, policy INTEGER,
                state TEXT, expires REAL, UNIQUE(run_id,requester,request_id));
            CREATE TABLE IF NOT EXISTS board_exchange(
                actor TEXT PRIMARY KEY, run_id TEXT, entry TEXT, expires REAL);
            UPDATE board_runs SET workspace_id=id WHERE workspace_id IS NULL;
            INSERT OR IGNORE INTO board_spaces SELECT root_id,workspace_id FROM board_runs WHERE closed=0;
        """)
        for run in db.execute("SELECT * FROM board_runs WHERE closed=0 AND roster IS NULL").fetchall():
            members = sorted(r[0] for r in db.execute("SELECT session_id FROM agent_session_tree_members WHERE root_id=?", (run["root_id"],)))
            council = set(json.loads(run["council"]))
            # Recover the highest selected member, even if the selected subtree skipped levels.
            parents = dict(db.execute("""SELECT child_id,parent_id FROM agent_bindings b WHERE active=1 AND NOT EXISTS
                (SELECT 1 FROM agent_bindings x WHERE x.active=1 AND x.parent_id=b.child_id AND x.child_id=b.parent_id)"""))
            roots = []
            for node in council:
                parent = parents.get(node)
                seen = set()
                while parent and parent not in seen and parent not in council:
                    seen.add(parent)
                    parent = parents.get(parent)
                if parent not in council:
                    roots.append(node)
            db.execute("UPDATE board_runs SET roster=?,council_root=? WHERE id=?",
                       (json.dumps(members), roots[0] if len(roots) == 1 else None, run["id"]))

    def defer_queue(self, db, actor, now):
        turn = self.exchanging(db, actor)
        if not turn:
            return
        for row in db.execute("""SELECT id FROM agent_tasks WHERE child_id=? AND status IN ('queued','resumable')
                AND id NOT IN (SELECT task FROM board_waits)""", (actor,)).fetchall():
            db.execute("INSERT INTO board_waits VALUES (?,?,?)", (row[0], actor, turn["expires"]))
            db.execute("UPDATE agent_tasks SET expires_at=expires_at+? WHERE id=?", (turn["expires"]-now,row[0]))

    def release_exchanges(self, db, now):
        for wait in db.execute("SELECT * FROM board_waits").fetchall():
            if wait["until"] > now and self.exchanging(db, wait["actor"]):
                continue
            db.execute("""UPDATE agent_tasks SET expires_at=expires_at-? WHERE id=?
                          AND status IN ('queued','resumable')""", (max(0,wait["until"]-now),wait["task"]))
            db.execute("DELETE FROM board_waits WHERE task=?", (wait["task"],))

    def scope_snapshot(self, db, run, source, target, kind):
        tree = self.host._tree_view(db, run["root_id"])
        members = self._roster(db, run["root_id"])
        if not {source,target} <= members:
            return None
        if kind == "join_council":
            scope = [run["council_root"], source in descendants(tree, run["council_root"]),
                     source in json.loads(run["council"])]
        else:
            scope = [tuple(r) for r in db.execute("""SELECT b.id,p.access FROM agent_bindings b
                LEFT JOIN board_permissions p ON p.binding=b.id AND p.run_id=?
                WHERE b.active=1 AND ((parent_id=? AND child_id=?) OR (parent_id=? AND child_id=?))
                ORDER BY b.id""", (run["id"],source,target,target,source))]
            if kind in ("remove","add_child","add_peer"):
                scope.append(sorted((e["parent_id"],e["child_id"]) for e in tree["links"]
                                    if e["child_id"] in (source,target)))
        return json.dumps([tree["topology"],run["admin"],scope,self.muted(db,run,source,target)])

    def refresh_changes(self, db, root):
        run = self.active(db, root)
        if not run:
            return
        for row in db.execute("""SELECT c.*, s.snapshot FROM board_changes c LEFT JOIN board_change_scopes s
                ON c.id=s.id WHERE c.run_id=? AND c.state='pending'""", (run["id"],)).fetchall():
            valid = row["snapshot"] and row["snapshot"] == self.scope_snapshot(
                db,run,row["requester"],row["target"],row["kind"])
            db.execute("UPDATE board_changes SET revision=?,policy=?,state=? WHERE id=?",
                       (run["revision"],run["policy_revision"],"pending" if valid else "expired",row["id"]))

    def bump(self, db, run, actor, action, obj):
        db.execute("UPDATE board_runs SET policy_revision=policy_revision+1 WHERE id=?", (run["id"],))
        self._audit(db, run["id"], actor, action, obj)
        self.refresh_changes(db, run["root_id"])

    def reconcile(self, db, root):
        run = self.active(db, root)
        if not run:
            return
        tree = self.host._tree_view(db, root)
        members = self._roster(db, root)
        changed = set(json.loads(run["roster"])) != members
        rid = run["id"]
        admin = run["admin"] if run["admin"] in members else None
        base = run["council_root"]
        eligible = descendants(tree, base) & members if base in members else set()
        old = set(json.loads(run["council"]))
        council = old & eligible
        # Removed grants cannot reappear when a route or member is restored.
        for actor in old - council:
            db.execute("""DELETE FROM board_readers WHERE reader=? AND entry_id IN
                (SELECT id FROM board_entries WHERE run_id=? AND scope='council')""", (actor, rid))
        for room in self._rooms(db, run):
            if not set(room["members"]) <= members:
                db.execute("UPDATE board_rooms SET state='revoked' WHERE id=?", (room["room_id"],))
                self._audit(db, rid, None, "room.revoked", room["room_id"])
        db.execute("""UPDATE board_entries SET state='withdrawn' WHERE run_id=? AND scope='direct'
            AND NOT EXISTS (SELECT 1 FROM agent_bindings b WHERE b.active=1 AND
            ((b.parent_id=author AND b.child_id=target) OR (b.child_id=author AND b.parent_id=target)))""", (rid,))
        db.execute("""UPDATE agent_graph_messages SET expires_at=0 WHERE seq IN
            (SELECT d.seq FROM board_delivery d JOIN board_entries e ON d.entry_id=e.id
             WHERE e.run_id=? AND e.state='withdrawn')""", (rid,))
        if changed:
            self.reconcile_workspace(db,run,members)
            db.execute("UPDATE board_runs SET allow_public=0,allow_status=0 WHERE id=?", (rid,))
            db.execute("""UPDATE board_entries SET state='withdrawn' WHERE run_id=?
                AND scope IN ('public','proposal')""", (rid,))
            for removed in set(json.loads(run["roster"])) - members:
                db.execute("""DELETE FROM board_readers WHERE reader=? AND entry_id IN
                    (SELECT id FROM board_entries WHERE run_id=?)""", (removed, rid))
        db.execute("""UPDATE board_runs SET admin=?,council=?,council_root=?,roster=? WHERE id=?""",
                   (admin, json.dumps(sorted(council)), base if council else None, json.dumps(sorted(members)), rid))
        if not db.execute("SELECT 1 FROM board_audit WHERE run_id=? AND action='topology.changed' AND object_id=?",
                          (rid, str(tree["revision"]))).fetchone():
            self._audit(db, rid, None, "topology.changed", str(tree["revision"]))
        self.refresh_changes(db, root)
        if changed or old != council:
            self.bump(db, run, None, "policy.reconciled", rid)

    def access(self, db, run, parent, child):
        row = db.execute("""SELECT b.id,p.access,EXISTS(SELECT 1 FROM agent_bindings x WHERE x.active=1
            AND x.parent_id=b.child_id AND x.child_id=b.parent_id) AS peer FROM agent_bindings b
            LEFT JOIN board_permissions p ON p.binding=b.id AND p.run_id=?
            WHERE b.parent_id=? AND b.child_id=? AND b.active=1""", (run["id"], parent, child)).fetchone()
        if not row:
            return None
        if row["peer"] and not run["peer_tasks"]:
            return "exchange"
        return row["access"] or "write"

    def changes(self, db, run, actor=None):
        rows = db.execute("""SELECT * FROM board_changes WHERE run_id=? AND state='pending'
            AND expires>? AND revision=? AND policy=? ORDER BY rowid DESC""",
            (run["id"], self.host._clock(), run["revision"], run["policy_revision"]))
        return [dict(change_id=r["id"], requester=r["requester"], target=r["target"], kind=r["kind"],
                     purpose=r["purpose"], expires_at=r["expires"], can_review=actor not in (r["requester"], r["target"]))
                for r in rows if actor is None or actor in (run["admin"], r["requester"])]

    def request_change(self, db, run, actor, data):
        if set(data) != {"target_id", "kind", "purpose", "request_id"}:
            raise ValueError("权限申请需要目标、类型、用途和请求 ID")
        target, kind = _text(data["target_id"], "target_id", limit=64), data["kind"]
        purpose = _text(data["purpose"], "purpose", limit=240)
        request = _text(data["request_id"], "request_id", limit=64)
        if (target == actor and kind != "join_council") or target not in self._roster(db, run["root_id"]):
            raise ValueError("请选择组内其他成员")
        digest = _digest(json.dumps([target, kind, purpose]))
        prior = db.execute("SELECT * FROM board_changes WHERE run_id=? AND requester=? AND request_id=?",
                           (run["id"], actor, request)).fetchone()
        if prior:
            if prior["fingerprint"] != digest:
                raise SessionConflict("申请编号已使用")
            state = prior["state"]
            if state == "pending" and (prior["expires"] <= self.host._clock() or
                    prior["revision"] != run["revision"] or prior["policy"] != run["policy_revision"]):
                state = "expired"
            return {"change_id": prior["id"], "state": state}
        self.plan(db, run, actor, target, kind)
        obj = uuid4().hex
        db.execute("INSERT INTO board_changes VALUES (?,?,?,?,?,?,?,?,?,?,'pending',?)",
                   (obj, run["id"], actor, request, digest, target, kind, purpose, run["revision"],
                    run["policy_revision"], self.host._clock()+3600))
        db.execute("INSERT INTO board_change_scopes VALUES (?,?)",
                   (obj,self.scope_snapshot(db,run,actor,target,kind)))
        self._audit(db, run["id"], actor, "change.requested", obj)
        if run["admin"] and run["admin"] not in (actor, target):
            self._signal(db, run["admin"], run["id"], "board_policy_review")
            self.schedule(db,run,actor,run["admin"],"review",obj)
        return {"change_id": obj, "state": "pending"}

    def plan(self, db, run, source, target, kind):
        tree = self.host._tree_view(db, run["root_id"])
        links, edges = tree["links"].copy(), tree.get("edges", []).copy()
        if kind == "join_council":
            if source != target or source not in descendants(tree, run["council_root"]):
                raise PermissionError("只能申请本人加入已开放的决策子树")
            if source in json.loads(run["council"]):
                raise SessionConflict("已经是决策成员")
            return tree, None
        if kind in ("wake","mute"):
            if not (self.access(db,run,source,target) or self.access(db,run,target,source)):
                raise PermissionError("仅直连成员可调整唤醒")
            return tree,None
        if kind in ("exchange", "read", "write"):
            if not self.access(db, run, source, target):
                raise PermissionError("请先申请连接")
            if kind != "exchange" and not run["peer_tasks"] and self.access(db, run, target, source):
                raise PermissionError("用户已禁用平级委派")
            return tree, None
        if kind in ("add_peer", "add_child") and (self.access(db, run, source, target)
                or self.access(db, run, target, source)):
            raise ValueError("已有连接，请先移除或直接申请委派权限")
        if kind == "add_peer":
            edges.append(dict(source_id=source, target_id=target))
        elif kind == "add_child":
            links.append(dict(parent_id=source, child_id=target))
        elif kind == "remove":
            edges = [e for e in edges if set(e.values()) != {source, target}]
            links = [e for e in links if set(e.values()) != {source, target}]
            if links == tree["links"] and edges == tree.get("edges", []):
                raise ValueError("连接不存在")
        else:
            raise ValueError("未知申请类别")
        routes = group_routes([m["session_id"] for m in tree["members"]], tree["topology"], "custom", links, edges)
        return tree, routes

    def set_access(self, db, staged, run, source, target, grant):
        if grant not in ("exchange", "read", "write"):
            raise ValueError("无效的方向权限")
        roster = self._roster(db, run["root_id"])
        if source not in roster or target not in roster:
            raise PermissionError("目标不在本组")
        self.plan(db, run, source, target, grant)
        binding = db.execute("""SELECT id FROM agent_bindings WHERE parent_id=? AND child_id=? AND active=1""",
                             (source, target)).fetchone()[0]
        # Cancel never-started work only. In-flight tasks retain their accepted contract.
        if grant != "write":
            tasks = db.execute("""SELECT * FROM agent_tasks WHERE binding_id=? AND attempt=0
                    AND status IN ('queued','suspended') AND (?='exchange' OR workspace_access='write')""",
                    (binding, grant)).fetchall()
            for task in tasks:
                db.execute("UPDATE agent_tasks SET status='cancelled',expires_at=NULL WHERE id=?", (task["id"],))
                self.host._task_event(db, staged, task, "cancelled")
        db.execute("INSERT OR REPLACE INTO board_permissions VALUES (?,?,?)", (run["id"], binding, grant))
        self._signal(db, source, run["id"], "board_access_changed")
        self._signal(db, target, run["id"], "board_access_changed")

    def review_change(self, db, staged, run, actor, data):
        item = next((c for c in self.changes(db, run, actor) if c["change_id"] == data.get("change_id")), None)
        if not item:
            raise SessionConflict("申请已失效，请刷新")
        if not item["can_review"]:
            raise PermissionError("不能审批涉及自己的变更")
        action = data.get("action")
        if action not in ("approve", "deny"):
            raise ValueError("请选择 approve 或 deny")
        source, target, kind = item["requester"], item["target"], item["kind"]
        if action == "approve":
            tree, routes = self.plan(db, run, source, target, kind)
            if routes is not None:
                self.host.require_idle_members(db, [source, target])
                self.host._apply_tree(db, staged, tree, "custom", routes, topology=tree["topology"],
                                      manager_id=tree["manager_id"])
            if kind == "join_council":
                db.execute("UPDATE board_runs SET council=? WHERE id=?",
                           (json.dumps(sorted([*json.loads(run["council"]), source])), run["id"]))
                self._signal(db, source, run["id"], "board_access_changed")
            elif kind in ("wake","mute"):
                self.set_wake(db,run,source,target,kind=="wake")
            elif kind != "remove":
                for a, b in [(source, target)] + ([(target, source)] if kind == "add_peer" else []):
                    self.set_access(db, staged, run, a, b, kind if routes is None else "exchange")
            self.bump(db, run, actor, "policy."+kind, item["change_id"])
        state = "approved" if action == "approve" else "denied"
        db.execute("UPDATE board_changes SET state=? WHERE id=?", (state, item["change_id"]))
        self._audit(db, run["id"], actor, "change."+state, item["change_id"])
        if action == "deny" or kind == "remove":
            self._signal(db, source, run["id"], "board_access_changed")
        self.schedule(db,run,actor,source,"decision",item["change_id"])
        return {"state": state, "change_id": item["change_id"]}

    def set_wake(self,db,run,source,target,enabled):
        self.plan(db,run,source,target,"wake")
        if type(enabled) is not bool:
            raise ValueError("唤醒权限必须是布尔值")
        args = (run["id"],source,target)
        if enabled:
            db.execute("DELETE FROM board_mutes WHERE run_id=? AND sender=? AND recipient=?",args)
        else:
            db.execute("INSERT OR IGNORE INTO board_mutes VALUES (?,?,?)",args)
            db.execute("""DELETE FROM board_wakes WHERE run_id=? AND sender=? AND recipient=?
                          AND kind IN ('exchange','result','extension') AND taken IS NULL""",args)
        self._signal(db,source,run["id"],"board_access_changed")

    def exchanging(self, db, actor):
        return db.execute("""SELECT x.* FROM board_exchange x JOIN board_runs r ON x.run_id=r.id
            JOIN agent_session_tree_members m ON r.root_id=m.root_id AND m.session_id=x.actor
            WHERE x.actor=? AND x.expires>? AND r.closed=0""", (actor, self.host._clock())).fetchone()

    def guard(self, db, actor):
        if self.exchanging(db, actor):
            raise PermissionError("正在信息交换，仅允许授权读取及原会话答复，请先结束交流")

    def exchange(self, db, run, actor, data):
        action = data.get("action")
        if action not in ("begin", "finish") or set(data) != {"action", "entry_id"}:
            raise ValueError("请选择 begin 或 finish 并指定 entry_id")
        entry = _text(data["entry_id"], "entry_id", limit=64)
        current = self.exchanging(db, actor)
        if current and current["entry"] != entry:
            raise SessionConflict("请先结束当前交流")
        if action == "finish":
            db.execute("DELETE FROM board_exchange WHERE actor=? AND entry=?", (actor, entry))
            self.release_exchanges(db, self.host._clock())
            if current:
                self._audit(db, run["id"], actor, "exchange.finish", entry)
            return {"mode": "idle"}
        row = self._visible(db, run, actor, entry)
        if row["section"] != "exchange" or row["scope"] not in ("direct", "room") or row["author"] == actor:
            raise PermissionError("只能处理收到的交流条目")
        if db.execute("""SELECT 1 FROM agent_tasks WHERE child_id=? AND status IN
                ('running','overdue','buffered')""", (actor,)).fetchone():
            raise SessionConflict("当前执行阶段尚未结束")
        if not current:
            self.release_exchanges(db,self.host._clock())
            db.execute("INSERT OR REPLACE INTO board_exchange VALUES (?,?,?,?)",
                       (actor, run["id"], entry, self.host._clock()+300))
            self.defer_queue(db, actor, self.host._clock())
            self._audit(db, run["id"], actor, "exchange.begin", entry)
        return {"mode": "exchange", "expires_at": self.exchanging(db, actor)["expires"],
                "allowed": ["board_read", "board_search", "board_overview", "reply", "finish"],
                "reply_target": row["author"] if row["scope"] == "direct" else row["target"],
                "message": self._read(db, run, actor, {"entry_id": entry})}

    def guard_operation(self, db, run, actor, operation, data):
        current = self.exchanging(db, actor)
        if not current or operation in ("search", "read", "retrieve", "exchange"):
            return
        if operation == "publish" and data.get("section") == "exchange":
            source = self._visible(db, run, actor, current["entry"])
            target = source["author"] if source["scope"] == "direct" else source["target"]
            if data.get("scope") == source["scope"] and data.get("target_id") == target:
                return
        self.guard(db, actor)

    def routes(self, db, run):
        routes = []
        for row in db.execute("""SELECT b.parent_id,b.child_id FROM agent_bindings b
                JOIN agent_session_tree_members m ON m.session_id=b.parent_id WHERE m.root_id=? AND b.active=1""",
                (run["root_id"],)):
            a, b = row
            routes.append(dict(source=a, target=b, access=self.access(db, run, a, b)))
        return routes

    def dashboard(self, db, run):
        tree = self.host._tree_view(db, run["root_id"])
        routes = self.routes(db,run)
        audit = [dict(r) for r in db.execute("""SELECT a.action,a.actor,a.created,c.requester,c.target,c.kind
            FROM board_audit a LEFT JOIN board_changes c ON c.id=a.object_id AND c.run_id=a.run_id
            WHERE a.run_id=? AND a.action NOT IN ('published','revised') AND a.action NOT LIKE 'exchange.%'
            ORDER BY seq DESC LIMIT 60""", (run["id"],))]
        public = [dict(title=r["title"], section=r["section"], body=json.loads(r["body"]),
                       **({"expert_id":r["target"]} if r["section"]=="expert" else {}))
                  for r in db.execute("""SELECT v.*,e.section,e.target FROM board_entries e JOIN board_versions v
                  ON v.entry_id=e.id AND v.version=e.version WHERE e.run_id=? AND e.scope='public'
                  AND e.state='published' ORDER BY v.seq DESC""", (run["id"],))] if run["allow_public"] else []
        muted = [list(r) for r in db.execute("SELECT sender,recipient FROM board_mutes WHERE run_id=?",(run["id"],))]
        return {**self._policy(run), "muted":muted,"tree": tree, "routes": routes, "admin": run["admin"],
                "council_root": run["council_root"], "council": json.loads(run["council"]), "rooms": self._rooms(db, run), "audit": audit,
                "verified_roles":{a:json.loads(v) for a,v in db.execute(
                    "SELECT actor,roles FROM board_verified_roles WHERE run_id=?",(run["id"],))},
                "regions":self.regions(db,run),"options":self.options(db,run),"help_posts":self.help_public(db,run),
                "changes": self.changes(db, run), "public": public, **self._status(db, run)}
