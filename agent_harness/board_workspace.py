"""Run-scoped regions, moderated publishing, anonymous questions and matching."""
import json
from uuid import uuid4

from .session_protocol import SessionConflict, DispatchRequestConflict, _text, _digest


from .board_matching import BoardMatching, channel, tags_of


class BoardWorkspace(BoardMatching):
    @staticmethod
    def init_workspace(db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS board_options(
                run_id TEXT PRIMARY KEY, moderation INTEGER, help INTEGER, routing INTEGER);
            CREATE TABLE IF NOT EXISTS board_regions(
                id TEXT PRIMARY KEY, run_id TEXT, name TEXT, members TEXT, deciders TEXT, active INTEGER);
            CREATE INDEX IF NOT EXISTS region_run ON board_regions(run_id,active);
            CREATE TABLE IF NOT EXISTS board_moderation(entry TEXT PRIMARY KEY, run_id TEXT);
            CREATE TABLE IF NOT EXISTS board_help(
                entry TEXT PRIMARY KEY, run_id TEXT, owner TEXT, tags TEXT, state TEXT,
                next_at REAL, expires REAL, wave INTEGER);
            CREATE INDEX IF NOT EXISTS help_pending ON board_help(state,next_at);
            CREATE TABLE IF NOT EXISTS board_responses(
                room TEXT PRIMARY KEY, entry TEXT, responder TEXT);
            CREATE INDEX IF NOT EXISTS help_rooms ON board_responses(entry,responder);
            CREATE TABLE IF NOT EXISTS board_subscriptions(
                run_id TEXT, actor TEXT, tags TEXT, PRIMARY KEY(run_id,actor));
            CREATE TABLE IF NOT EXISTS board_assignments(
                entry TEXT PRIMARY KEY, run_id TEXT, actor TEXT, fingerprint TEXT, receipt TEXT);
        """)

        BoardMatching.init_matching(db)

    @staticmethod
    def options(db,run):
        row = db.execute("SELECT * FROM board_options WHERE run_id=?", (run["id"],)).fetchone()
        return {k: bool(row and row[k]) for k in ("moderation","help","routing")}

    def configure_workspace(self,db,run,op,data):
        if type(data.get("policy_revision")) is not int or data["policy_revision"] != run["policy_revision"]:
            raise SessionConflict("权限版本已变化")
        rid = run["id"]
        if op == "options":
            flags = [data.get(k) for k in ("moderation","help","routing")]
            if any(type(v) is not bool for v in flags):
                raise ValueError("必须明确指定三个开关")
            if flags[0] and not run["admin"]:
                raise ValueError("请先配置架构管理员")
            if flags[0] and not run["allow_public"]:
                if data.get("enable_public") is not True:
                    raise ValueError("需用户明确开启公告")
                db.execute("UPDATE board_runs SET allow_public=1 WHERE id=?",(rid,))
            db.execute("INSERT OR REPLACE INTO board_options VALUES(?,?,?,?)",(rid,*flags))
            if not flags[0]:
                db.execute("DELETE FROM board_moderation WHERE run_id=?", (rid,))
            if not flags[1]:
                self.disable_help(db,run)
            obj = rid
        elif op == "verify-roles":
            obj = _text(data.get("target"), "target", limit=64)
            if obj not in self._roster(db,run["root_id"]):
                raise PermissionError("仅可核验本组成员")
            db.execute("INSERT OR REPLACE INTO board_verified_roles VALUES(?,?,?)",
                       (rid, obj, json.dumps(tags_of(data.get("roles")))))
            self.refresh_matching(db,run)
        elif op == "create-region":
            from .strict_board import _members
            members = _members(data.get("members"))
            deciders = _members(data.get("deciders",[]))
            if len(members)<2 or not set(deciders)<=set(members)<=self._roster(db,run["root_id"]):
                raise ValueError("区域至少两名组内成员，决策者必须属于区域")
            obj = uuid4().hex
            db.execute("INSERT INTO board_regions VALUES(?,?,?,?,?,1)",(obj,rid,
                _text(data.get("name"),"name",limit=60),json.dumps(members),json.dumps(deciders)))
            self.privacy(db,rid,channel("region",obj),data.get("privacy",0))
            for m in members:
                self._signal(db,m,rid,"board_access_changed")
        else:
            obj = _text(data.get("region_id"),"region_id",limit=64)
            self.close_region(db,rid,obj)
        self.bump(db, run, None, op, obj)

    def help_public(self,db,run):
        return [dict(entry_id=r["entry"],title=r["title"],body=json.loads(r["body"]),
                     tags=json.loads(r["tags"]),state=r["state"],expires_at=r["expires"],**self.help_details(db,r["entry"]))
                for r in db.execute("""SELECT h.*,v.title,v.body FROM board_help h
                    JOIN board_versions v ON v.entry_id=h.entry AND v.version=1
                    WHERE h.run_id=? AND h.state IN ('open','matched') AND h.expires>?
                    ORDER BY v.seq DESC LIMIT 100""",(run["id"],self.host._clock()))]

    def close_region(self,db,rid,region):
        if not db.execute("UPDATE board_regions SET active=0 WHERE id=? AND run_id=? AND active=1",
                          (region,rid)).rowcount:
            raise SessionConflict("区域不存在或已关闭")
        db.execute("""UPDATE board_entries SET state='withdrawn' WHERE run_id=?
            AND scope IN ('region','regional_council') AND target=?""",(rid,region))

    def regions(self,db,run,actor=None):
        result=[]
        for r in db.execute("SELECT * FROM board_regions WHERE run_id=? AND active=1",(run["id"],)):
            members,deciders=json.loads(r["members"]),json.loads(r["deciders"])
            if actor is None or actor in members:
                result.append(dict(region_id=r["id"],privacy=self.privacy(db,run["id"],channel("region",r["id"])),name=r["name"],members=members,
                                   can_decide=actor in deciders,**({"deciders":deciders} if actor is None else {})))
        return result

    def region_readers(self,db,run,actor,target,scope):
        r=db.execute("SELECT * FROM board_regions WHERE run_id=? AND id=? AND active=1",
                     (run["id"],target)).fetchone()
        readers=json.loads(r["deciders" if scope=="regional_council" else "members"]) if r else []
        if actor not in readers:
            raise PermissionError("没有本区域权限")
        return readers

    def reconcile_workspace(self,db,run,members):
        for region in self.regions(db,run):
            if not set(region["members"]) <= members:
                self.close_region(db,run["id"],region["region_id"])
        self.disable_help(db,run)
        for table in ("board_options","board_moderation","board_subscriptions","board_declarations","board_verified_roles"):
            db.execute(f"DELETE FROM {table} WHERE run_id=?", (run["id"],))

    def workspace_view(self,db,run,actor):
        flags=self.options(db,run)
        rid=run["id"]
        view={"options":flags,"regions":self.regions(db,run,actor),
              "can_review_publications":bool(flags["moderation"] and actor==run["admin"])}
        sub=db.execute("SELECT tags FROM board_subscriptions WHERE run_id=? AND actor=?",(rid,actor)).fetchone()
        view["declarations"]=self.declarations(db,run,actor)
        view["subscriptions"]=json.loads(sub[0]) if sub else None
        if flags["routing"]:
            # Only the author sees the link between a regional post and a private task.
            rows = db.execute("""SELECT e.id AS entry_id, e.target AS region_id, e.version,
                v.title, a.receipt FROM board_entries e
                JOIN board_readers r ON r.entry_id=e.id AND r.reader=e.author
                JOIN board_regions g ON g.id=e.target AND g.active=1 AND g.run_id=e.run_id
                JOIN board_versions v ON v.entry_id=e.id AND v.version=e.version
                LEFT JOIN board_assignments a ON a.entry=e.id AND a.actor=e.author
                WHERE e.run_id=? AND e.author=? AND e.scope='region' AND e.section='issue'
                AND e.state='published' ORDER BY a.entry IS NULL DESC, v.seq DESC LIMIT 32""",(rid,actor))
            view["unassigned_issues"] = []
            view["assigned_issues"] = []
            for row in rows:
                item = dict(row)
                receipt = item.pop("receipt")
                if not receipt:
                    view["unassigned_issues"].append(item)
                    continue
                task_id = json.loads(receipt)["tasks"][0]["task_id"]
                task = db.execute("SELECT status FROM agent_tasks WHERE id=? AND parent_id=?",
                                  (task_id,actor)).fetchone()
                if task:
                    view["assigned_issues"].append(dict(**item, task_id=task_id, status=task[0]))
        if view["can_review_publications"]:
            view["publication_queue"]=[dict(entry_id=r[0],section=r[1],title=r[2]) for r in db.execute("""
                SELECT e.id,e.section,v.title FROM board_moderation m JOIN board_entries e ON e.id=m.entry
                JOIN board_versions v ON e.id=v.entry_id AND v.version=e.version
                WHERE m.run_id=? AND e.state='pending' AND e.author<>? ORDER BY v.seq LIMIT 32""",(rid,actor))]
        if flags["help"]:
            view["help_posts"]=[dict(entry_id=r["entry"],tags=json.loads(r["tags"]),state=r["state"],
                mine=r["owner"]==actor,matching=r["outcome"],required_role=r["role"],expires_at=r["expires"]) for r in db.execute("""
                SELECT * FROM board_help LEFT JOIN board_matching USING(entry) WHERE run_id=? AND state IN ('open','matched')
                AND expires>? ORDER BY board_help.rowid DESC LIMIT 100""",(rid,self.host._clock()))]
        return view

    def publication(self,db,run,actor,data):
        entry=_text(data.get("entry_id"),"entry_id",limit=64)
        if actor!=run["admin"] or not self.options(db,run)["moderation"]:
            raise PermissionError("未获得公告审核授权")
        if data.get("action")=="withdraw":
            if not db.execute("""UPDATE board_entries SET state='withdrawn' WHERE id=? AND run_id=?
                    AND scope='public' AND state='published' AND id IN
                    (SELECT object_id FROM board_audit WHERE action='publication.created' AND actor=?)""",
                    (entry,run["id"],actor)).rowcount:
                raise PermissionError("仅能撤回本人审核发布的公告")
            self._audit(db,run["id"],actor,"withdrawn",entry)
            return {"state":"withdrawn"}
        row=db.execute("""SELECT e.*,v.title,v.body FROM board_moderation m JOIN board_entries e ON e.id=m.entry
            JOIN board_versions v ON v.entry_id=e.id AND v.version=e.version
            WHERE e.run_id=? AND e.id=? AND e.scope='proposal' AND e.state='pending' AND e.author<>?""",
            (run["id"],entry,actor)).fetchone()
        if not row:
            raise PermissionError("无权审核该提案或提案已处理")
        if data.get("action")=="inspect":
            return dict(section=row["section"],title=row["title"],body=json.loads(row["body"]),
                        **({"expert_id":row["author"]} if row["section"]=="expert" else {}))
        return self._review_proposal(db,run,data,actor)

    def tags(self,db,rid,actor):
        sub=db.execute("SELECT tags FROM board_subscriptions WHERE run_id=? AND actor=?",(rid,actor)).fetchone()
        if sub:
            return set(json.loads(sub[0]))
        row=db.execute("SELECT body FROM agent_session_profiles WHERE session_id=?",(actor,)).fetchone()
        return {v.casefold() for v in json.loads(row[0])["capabilities"]} if row else set()

    def post_help(self,db,run,actor,data):
        if not self.options(db,run)["help"]:
            raise PermissionError("未启用匿名求助")
        now=self.host._clock()
        if db.execute("""SELECT count(*) FROM board_help WHERE run_id=? AND owner=?
            AND state IN ('open','matched') AND expires>?""",(run["id"],actor,now)).fetchone()[0]>=5:
            raise SessionConflict("最多同时保留五个未关闭问题")
        section=data.get("section")
        if section not in ("question","help"):
            raise ValueError("请选择 question 或 help")
        tags=tags_of(data.get("tags",[]))
        self.check_export(db,run["id"],actor,tags,str(data.get("title"))+" "+str(data.get("body")),public=True)
        self.anonymous_text(" ".join([str(data.get(k,"")) for k in ("title","body","required_role")]+tags))
        # The public entry and every public projection omit the source identity.
        obj=self._insert(db,run["id"],"help",None,section,None,
            _text(data.get("title"),"title",limit=96),_text(data.get("body"),"body",limit=600),
            self._roster(db,run["root_id"]))
        db.execute("INSERT INTO board_help VALUES(?,?,?,?,'open',?,?,0)",
                   (obj,run["id"],actor,json.dumps(tags),now,now+86400))
        self.init_help(db,run,actor,obj,data,now)
        self.track(db,run,actor,"help",obj)
        self.match_help(db,now)
        return obj

    def disable_help(self,db,run):
        for row in db.execute("SELECT entry FROM board_help WHERE run_id=? AND state<>'closed'",
                              (run["id"],)).fetchall():
            self.close_help(db,run,row[0])

    def close_help(self,db,run,entry):
        db.execute("UPDATE board_help SET state='closed' WHERE entry=?",(entry,))
        db.execute("UPDATE board_entries SET state='withdrawn' WHERE id=? AND run_id=?",(entry,run["id"]))
        for r in db.execute("""SELECT room FROM board_responses JOIN board_rooms ON room=id
                WHERE entry=? AND state IN ('pending','approved')""",(entry,)).fetchall():
            db.execute("UPDATE board_rooms SET state='revoked',expires_at=? WHERE id=?",(self.host._clock(),r[0]))
            self._audit(db,run["id"],None,"room.revoked",r[0])

    def respond_help(self,db,run,actor,data):
        entry=_text(data.get("entry_id"),"entry_id",limit=64)
        h=db.execute("SELECT * FROM board_help JOIN board_matching USING(entry) WHERE entry=? AND run_id=? AND state='open' AND expires>? AND outcome<>'answered'",
                     (entry,run["id"],self.host._clock())).fetchone()
        if not h or h["owner"]==actor:
            raise PermissionError("求助不可应答")
        if db.execute("""SELECT 1 FROM board_responses JOIN board_rooms ON room=id
                WHERE entry=? AND responder=? AND state='pending' AND expires_at>?""",
                (entry,actor,self.host._clock())).fetchone():
            raise SessionConflict("已申请参与该求助")
        room=self.help_reply(db,run,actor,h,data)
        if not room:
            return entry
        db.execute("UPDATE board_rooms SET expires_at=min(expires_at,?) WHERE id=?",(h["expires"],room))
        db.execute("INSERT INTO board_responses VALUES(?,?,?)",(room,entry,actor))
        return room

    def review_help_room(self,db,run,room,action):
        h=db.execute("""SELECT h.*,m.role,r.responder FROM board_help h JOIN board_matching m USING(entry) JOIN board_responses r ON r.entry=h.entry
            WHERE r.room=? AND h.run_id=?""",(room,run["id"])).fetchone()
        if not h:
            return
        now=self.host._clock()
        if action=="approve":
            if h["state"]!="open" or h["expires"]<=now:
                raise SessionConflict("求助已匹配或过期")
            if not self.eligible(db,h,h["responder"]):
                raise PermissionError("应答权限已变更")
            db.execute("UPDATE board_matching SET outcome='matched' WHERE entry=?", (h["entry"],))
            ttl = db.execute("SELECT ttl FROM board_rooms WHERE id=?", (room,)).fetchone()[0]
            until = min(h["expires"],now+ttl)
            db.execute("UPDATE board_help SET state='matched',next_at=?,expires=? WHERE entry=?",
                       (until,until,h["entry"]))
            db.execute("UPDATE board_rooms SET state='denied' WHERE state='pending' AND id<>? AND id IN "
                       "(SELECT room FROM board_responses WHERE entry=?)",(room,h["entry"]))
            self.schedule(db,run,None,h["owner"],"help_matched",room)
            return until
        elif action=="deny":
            db.execute("""UPDATE board_help SET next_at=? WHERE entry=? AND state='open'
                AND entry IN (SELECT entry FROM board_matching WHERE outcome='searching')""",(now,h["entry"]))
        elif action=="revoke":
            self.close_help(db,run,h["entry"])

    def schedule_issue(self,db,staged,run,actor,token,data):
        """Owner opts in for a single issue. Match a reader, never forward arbitrary board text."""
        if set(data)-{"entry_id","expected_version","instruction","tags","upstream"}:
            raise ValueError("区域问题只支持只读调度，请检查参数")
        entry=_text(data.get("entry_id"),"entry_id",limit=64)
        row=self._visible(db,run,actor,entry)
        if not self.options(db,run)["routing"] or row["scope"]!="region" or row["section"]!="issue" or row["author"]!=actor:
            raise PermissionError("仅已开启调度的区域问题作者可发起调度")
        tags=set(tags_of(data.get("tags")))
        if not tags:
            raise ValueError("至少选择一个能力标签")
        digest=_digest(json.dumps(data,sort_keys=True))
        old=db.execute("SELECT * FROM board_assignments WHERE entry=?", (entry,)).fetchone()
        if old:
            if old["fingerprint"]!=digest:
                raise DispatchRequestConflict("问题已派单")
            return json.loads(old["receipt"])
        if type(data.get("expected_version")) is not int or row["version"]!=data["expected_version"]:
            raise SessionConflict("问题版本已变化")
        host=self.host
        host._expire(db,staged)
        outer=host._running_stage(db,token,data["upstream"]) if data.get("upstream") is not None else None
        if outer is None and db.execute("SELECT 1 FROM agent_tasks WHERE child_id=? AND status IN ('running','overdue')",
                                       (actor,)).fetchone():
            raise SessionConflict("须携带上游任务")
        if outer and outer["overall_deadline_at"]<=host._clock():
            raise SessionConflict("上游已超时")
        graph=host._session_tree(db,actor)["graph_id"]
        candidates=[]
        for target in self.region_readers(db,run,actor,row["target"],"region"):
            if target==actor or self.access(db,run,actor,target) not in ("read","write"):
                continue
            if host._presence(db,target)["status"] in ("offline","suspended"):
                continue
            score=len(tags & self.tags(db,run["id"],target))
            if score:
                load=db.execute("""SELECT count(*) FROM agent_tasks WHERE child_id=? AND
                    status IN ('running','overdue','queued','resumable','waiting_subtask')""",(target,)).fetchone()[0]
                candidates.append((-score,load,target))
        instruction=_text(data.get("instruction"),"instruction",limit=2000)
        for _,_,target in sorted(candidates):
            prepared=host._prepare_tasks([dict(child_id=target,workspace_access="read",delivery_policy="private",
                instruction=instruction,context="区域问题 "+entry+" 版本 "+str(row["version"])+"，用 board_read 核实。")])
            try:
                # Validate before enqueue. Never catch a failure after writes begin.
                host._validate_targets(db,actor,prepared,graph,outer,False)
            except (SessionConflict,PermissionError):
                continue
            receipt=host._enqueue_tasks(db,staged,actor,prepared,graph,outer,True)
            db.execute("INSERT INTO board_assignments VALUES(?,?,?,?,?)",
                       (entry,run["id"],actor,digest,json.dumps(receipt)))
            self._audit(db,run["id"],actor,"issue.assigned",entry)
            return receipt
        return {"status":"unmatched","tasks":[]}

    def workspace_action(self,db,run,actor,op,data):
        allowed = {
            "review-publication":{"entry_id","action","title","body"},
            "subscribe":{"tags"},
            "close-help":{"entry_id"},
            "request-help":{"section","title","body","tags","request_id","required_role"},
            "respond-help":{"entry_id","request_id","ttl_seconds","action","answer","source_entry"},
        }
        if set(data)-allowed[op]:
            raise ValueError("黑板操作包含未知字段")
        if op=="review-publication":
            return self.publication(db,run,actor,data)
        if op=="subscribe":
            tags=tags_of(data.get("tags"))
            db.execute("INSERT OR REPLACE INTO board_subscriptions VALUES(?,?,?)",
                       (run["id"],actor,json.dumps(tags)))
            self.refresh_matching(db,run)
            return {"tags":tags}
        if op=="close-help":
            entry=_text(data.get("entry_id"),"entry_id",limit=64)
            h=db.execute("SELECT * FROM board_help WHERE entry=? AND run_id=?",(entry,run["id"])).fetchone()
            if not h or actor not in (h["owner"],run["admin"]):
                raise PermissionError("仅发布者或管理员可关闭")
            self.close_help(db,run,entry)
            return {"state":"closed"}
        req=_text(data.pop("request_id",None),"request_id",limit=64)
        key=(run["id"],actor,req)
        digest=_digest(json.dumps([op,data],sort_keys=True))
        old=db.execute("SELECT * FROM board_requests WHERE run_id=? AND actor=? AND request_id=?",key).fetchone()
        if old and old["fingerprint"]!=digest:
            raise DispatchRequestConflict("请求号冲突")
        if old:
            obj=old["object_id"]
        else:
            obj=(self.post_help if op=="request-help" else self.respond_help)(db,run,actor,data)
            db.execute("INSERT INTO board_requests VALUES(?,?,?,?,?)",(*key,digest,obj))
        key = "room_id" if op=="respond-help" and data.get("action","room")=="room" else "entry_id"
        return {key:obj,"replayed":bool(old)}
