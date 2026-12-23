"""Run-local discovery. Scope membership and permission to reuse are independent."""
import json
import re

from .session_protocol import _text


def tags_of(values):
    if not isinstance(values, list) or len(values) > 8:
        raise ValueError("最多 8 个标签")
    return sorted({_text(t, "tag", limit=48).casefold() for t in values})


def channel(scope, target=None, author=None):
    if scope == "direct":
        return json.dumps(["direct", *sorted((author, target))])
    if scope == "private":
        target = author
    if scope == "regional_council":
        scope = "region"
    return json.dumps([scope, target])


# Deliberately deterministic. Never send questions or private entries to an embedding service.
ALIASES = ({"冷链", "低温运输", "冷藏物流"}, {"运力", "载重", "运输容量"},
           {"库存", "存量", "可用储备"}, {"通行证", "通行许可", "放行凭证"},
           {"损耗", "折损", "损失率"}, {"有效期", "保质期", "保鲜期"})


def related(a, b):
    return a == b or (min(len(a), len(b)) >= 2 and (a in b or b in a)) or any(
        a in group and b in group for group in ALIASES)


class BoardMatching:
    @staticmethod
    def init_matching(db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS board_privacy(
                run_id TEXT, channel TEXT, level INTEGER, PRIMARY KEY(run_id,channel));
            CREATE TABLE IF NOT EXISTS board_declarations(
                run_id TEXT, actor TEXT, source TEXT, category TEXT, tags TEXT, until REAL,
                PRIMARY KEY(run_id,actor,source,category));
            CREATE INDEX IF NOT EXISTS declaration_sources ON board_declarations(source,actor);
            CREATE TABLE IF NOT EXISTS board_verified_roles(
                run_id TEXT, actor TEXT, roles TEXT, PRIMARY KEY(run_id,actor));
            CREATE TABLE IF NOT EXISTS board_matching(
                entry TEXT PRIMARY KEY, deadline REAL, outcome TEXT, role TEXT, answer TEXT);
            CREATE TABLE IF NOT EXISTS board_feedback(
                entry TEXT, actor TEXT, reason TEXT, PRIMARY KEY(entry,actor));
        """)
        # Existing unanswered posts retain their audience and acquire a bounded retry window.
        db.execute("""INSERT OR IGNORE INTO board_matching
            SELECT entry,min(next_at+65,expires),CASE WHEN state='matched' THEN 'matched'
                ELSE 'searching' END,NULL,NULL FROM board_help
            WHERE state IN ('open','matched')""")

    @staticmethod
    def privacy(db, rid, key, raise_to=0):
        if type(raise_to) is not int or raise_to not in (0, 1, 2):
            raise ValueError("privacy 只能为 0 普通、1 限制或 2 高保密")
        if raise_to:
            db.execute("""INSERT INTO board_privacy VALUES(?,?,?) ON CONFLICT
                DO UPDATE SET level=max(level,excluded.level)""", (rid, key, raise_to))
        row = db.execute("SELECT level FROM board_privacy WHERE run_id=? AND channel=?", (rid, key)).fetchone()
        return row[0] if row else 0

    def sensitivity(self, db, row):
        return self.privacy(db, row["run_id"], channel(row["scope"], row["target"], row["author"]))

    def check_export(self, db, rid, actor, tags, text="", *, public=False, destination=None):
        """Block known protected topics, references and verbatim copies, even after access is revoked."""
        rules = dict(db.execute("SELECT channel,level FROM board_privacy WHERE run_id=?", (rid,)))
        if not rules:
            return
        for row in db.execute("""SELECT e.*,v.title,v.body FROM board_entries e
                JOIN board_versions v ON v.entry_id=e.id
                WHERE e.run_id=? AND (e.author=? OR EXISTS
                (SELECT 1 FROM board_readers a WHERE a.entry_id=e.id AND a.reader=? AND a.seen>0)
                OR EXISTS (SELECT 1 FROM board_declarations d WHERE d.source=e.id AND d.actor=?))""",
                (rid, actor, actor, actor)):
            key = channel(row["scope"], row["target"], row["author"])
            level = rules.get(key, 0)
            if not level or key == destination or (level == 1 and not public):
                continue
            body = json.loads(row["body"])
            terms = {row["id"]}
            if row["section"] != "communication":
                terms.add(row["title"].casefold())
            if isinstance(body, dict):
                terms.update(v.casefold() for k,v in body.items() if isinstance(v,str)
                             and k in ("instruction","content","text","context","message","output") and v.strip())
            elif isinstance(body, str):
                terms.add(body.casefold())
            for (declared,) in db.execute("SELECT tags FROM board_declarations WHERE source=?", (row["id"],)):
                terms.update(json.loads(declared))
            if (any(related(a, b) for a in tags for b in terms)
                    or any((len(b) >= 2 and b in text.casefold()) or b==text.casefold().strip() for b in terms)):
                raise PermissionError("来源受限，禁止跨区披露或应答")

    def declare(self, db, run, actor, data):
        categories = {"capabilities", "knowledge", "recent_work"}
        if set(data) - categories - {"source_entry"} or not categories.intersection(data):
            raise ValueError("请指定声明类别")
        rid = run["id"]
        source = data.get("source_entry", "")
        if "source_entry" in data:
            row = self._visible(db, run, actor, source)
            if self.sensitivity(db, row) >= 2 or row["scope"] in ("help", "proposal"):
                raise PermissionError("该来源不可用于声明")
        for category in categories.intersection(data):
            values = tags_of(data[category])
            self.check_export(db, rid, actor, values)
            until = self.host._clock() + 86400 if category == "recent_work" else None
            db.execute("INSERT OR REPLACE INTO board_declarations VALUES(?,?,?,?,?,?)",
                       (rid, actor, source, category, json.dumps(values), until))
        self.refresh_matching(db,run)
        return self.declarations(db, run, actor)

    def refresh_matching(self, db, run):
        # Reconsider unfilled requests when new declarations or permissions arrive.
        now = self.host._clock()
        if db.execute("""UPDATE board_help SET next_at=? WHERE run_id=? AND state='open'
                AND entry IN (SELECT entry FROM board_matching WHERE outcome='searching')
                AND NOT EXISTS (SELECT 1 FROM board_wakes WHERE ref=board_help.entry
                  AND kind='help' AND NOT EXISTS (SELECT 1 FROM board_feedback f WHERE f.entry=ref
                  AND f.actor=recipient))""", (now,run["id"])).rowcount:
            self.match_help(db,now)

    def declarations(self, db, run, actor):
        groups = dict(capabilities=set(), knowledge=set(), recent_work=set())
        for row in db.execute("""SELECT * FROM board_declarations WHERE run_id=? AND actor=?
                AND (until IS NULL OR until>?)""", (run["id"], actor, self.host._clock())):
            if row["source"]:
                try:
                    source = self._visible(db, run, actor, row["source"])
                except PermissionError:
                    continue
                if self.sensitivity(db, source) >= 2:
                    continue
            groups[row["category"]].update(json.loads(row["tags"]))
        return {k: sorted(v) for k, v in groups.items()}

    def help_score(self, db, run, member, requested, wave):
        sub = db.execute("SELECT tags FROM board_subscriptions WHERE run_id=? AND actor=?",
                         (run["id"], member)).fetchone()
        tags = self.tags(db, run["id"], member)
        if not sub:
            for values in self.declarations(db, run, member).values():
                tags.update(values)
            if run["allow_public"]:
                for (title,) in db.execute("""SELECT v.title FROM board_entries e JOIN board_versions v
                    ON v.entry_id=e.id AND v.version=e.version WHERE e.run_id=? AND e.target=?
                    AND e.scope='public' AND e.section='expert' AND e.state='published'""",
                    (run["id"], member)):
                    tags.update(re.split(r"[,，、\s]+", title.casefold()))
        if requested & tags:
            return 10 + len(requested & tags)
        if wave and any(related(a, b) for a in requested for b in tags):
            return 2
        return int(wave >= 2 and bool(sub) and "通用求助" in tags)

    def eligible(self, db, h, actor, *, public=False, text=""):
        if h["role"]:
            row = db.execute("SELECT roles FROM board_verified_roles WHERE run_id=? AND actor=?",
                             (h["run_id"], actor)).fetchone()
            if public or not row or h["role"] not in json.loads(row[0]):
                return False
        try:
            self.check_export(db, h["run_id"], actor, json.loads(h["tags"]), text, public=public)
        except PermissionError:
            return False
        return True

    def init_help(self, db, run, actor, entry, data, now):
        role = data.get("required_role")
        if role is not None:
            role = _text(role, "required_role", limit=48).casefold()
        deadline = db.execute("""SELECT min(t.overall_deadline_at) FROM agent_tasks t
            JOIN board_tasks b ON b.task_id=t.id WHERE b.run_id=? AND t.child_id=?
            AND t.status IN ('running','overdue')""", (run["id"], actor)).fetchone()[0]
        end = min(now + 65, now + .8 * (deadline - now)) if deadline else now + 65
        db.execute("INSERT INTO board_matching VALUES(?,?,'searching',?,NULL)", (entry, end, role))

    def match_help(self, db, now):
        for h in db.execute("""SELECT h.*,m.* FROM board_help h JOIN board_matching m USING(entry)
                WHERE h.state IN ('open','matched') AND (h.next_at<=? OR h.expires<=?)
                AND h.run_id IN (SELECT id FROM board_runs WHERE closed=0) ORDER BY h.next_at LIMIT 32""",
                (now, now)).fetchall():
            run = db.execute("SELECT * FROM board_runs WHERE id=?", (h["run_id"],)).fetchone()
            if h["expires"] <= now or h["state"] == "matched":
                self.close_help(db, run, h["entry"])
                continue
            entry = h["entry"]
            if h["outcome"] != "searching":
                continue
            if now >= h["deadline"]:
                pending = db.execute("""SELECT min(r.expires_at) FROM board_rooms r JOIN board_responses p
                    ON p.room=r.id WHERE p.entry=? AND r.state='pending' AND r.expires_at>?""",
                    (entry,now)).fetchone()[0]
                if pending:
                    db.execute("UPDATE board_help SET next_at=? WHERE entry=?", (pending,entry))
                    continue
                db.execute("UPDATE board_matching SET outcome='unmatched' WHERE entry=?", (entry,))
                db.execute("UPDATE board_help SET next_at=expires WHERE entry=?", (entry,))
                self.schedule(db, run, None, h["owner"], "help_unmatched", entry)
                continue
            tags = set(json.loads(h["tags"]))
            notified = {r[0] for r in db.execute("""SELECT recipient FROM board_wakes WHERE ref=?
                UNION SELECT actor FROM board_feedback WHERE entry=?""", (entry,entry))}
            roster = self._roster(db, run["root_id"]) - notified - {h["owner"]}
            wave = min(h["wave"], 2)
            while True:
                candidates = []
                for member in roster:
                    score = self.help_score(db, run, member, tags, wave)
                    if not score or not self.eligible(db, h, member):
                        continue
                    status = self.host._presence(db, member)["status"]
                    if status in ("offline", "suspended"):
                        continue
                    busy = db.execute("""SELECT 1 FROM agent_tasks WHERE child_id=?
                        AND status IN ('running','overdue')""", (member,)).fetchone()
                    candidates.append((bool(busy), -score, status != "online", member))
                if candidates or wave == 2:
                    break
                wave += 1
            for *_, target in sorted(candidates)[:2]:
                self.schedule(db, run, None, target, "help", entry)
            # Reserve a share of a short remaining task budget for each wider round.
            wait = (15, 20, 30)[wave]
            remaining = h["deadline"]-now
            next_at = now + min(wait,remaining*wait/(65,50,30)[wave])
            if wave == 2:
                next_at = h["deadline"] if candidates else min(now+15,h["deadline"])
            db.execute("UPDATE board_help SET wave=?,next_at=? WHERE entry=?",
                       (wave + 1, next_at, entry))

    @staticmethod
    def help_details(db, entry):
        row = db.execute("SELECT outcome,role,answer FROM board_matching WHERE entry=?", (entry,)).fetchone()
        return dict(matching=row[0], required_role=row[1], answer=row[2]) if row else {}

    @staticmethod
    def anonymous_text(text):
        from .strict_board import _REFERENCE
        if _REFERENCE.search(text):
            raise ValueError("匿名内容不可携带会话、任务或条目标识")

    def help_reply(self, db, run, actor, h, data):
        entry = h["entry"]
        now = self.host._clock()
        action = data.get("action", "room")
        if "answer" in data and (action!="answer" or not isinstance(data["answer"],str)):
            raise ValueError("仅 answer 支持答复文本")
        if action in ("busy", "insufficient", "unauthorized", "declined"):
            if not db.execute("SELECT 1 FROM board_wakes WHERE ref=? AND recipient=? AND kind='help'",
                              (entry, actor)).fetchone():
                raise PermissionError("仅被通知者可反馈")
            db.execute("INSERT OR REPLACE INTO board_feedback VALUES(?,?,?)", (entry, actor, action))
            if h["outcome"] == "searching":
                db.execute("UPDATE board_help SET next_at=? WHERE entry=?", (now, entry))
            self.match_help(db, now)
            return
        if "source_entry" in data:
            source = self._visible(db,run,actor,data["source_entry"])
            if self.sensitivity(db,source) >= (1 if action=="answer" else 2):
                raise PermissionError("不可跨区使用该来源")
        if not self.eligible(db, h, actor, public=action == "answer", text=data.get("answer", "")):
            raise PermissionError("无应答权限")
        if action == "room":
            return self._request_room(db, run, actor, dict(members=[h["owner"]], purpose="匿名求助 "+entry,
                                      ttl_seconds=data.get("ttl_seconds", 900), privacy=1))
        if action != "answer":
            raise ValueError("未知反馈类型")
        answer = _text(data.get("answer"), "answer", limit=600)
        self.anonymous_text(answer)
        if not db.execute("SELECT 1 FROM board_entries WHERE id=? AND section='question'", (entry,)).fetchone():
            raise PermissionError("此求助只允许申请讨论区")
        db.execute("UPDATE board_matching SET outcome='answered',answer=? WHERE entry=?", (answer, entry))
        db.execute("UPDATE board_help SET next_at=expires WHERE entry=?", (entry,))
        db.execute("""UPDATE board_rooms SET state='denied' WHERE state='pending'
            AND id IN (SELECT room FROM board_responses WHERE entry=?)""", (entry,))
        self.schedule(db, run, None, h["owner"], "help_answered", entry)
