import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from experiments.communication_lab.common import Lab, stage
from agent_harness.session_protocol import SessionConflict


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.now=100
        self.lab=self.enterContext(Lab("hybrid", ["AB","BC","BD"],lambda *a,**kw: None,
                                      peer_edges=[],clock=lambda:self.now))
        self.h=self.lab.host
        self.ids=self.lab.ids
        self.t=self.lab.t
        self.b=self.h.board
        self.run=self.b.operator(self.ids["A"],1,"open",admin_id=self.ids["A"])["run_id"]

    def op(self,operation,**kw):
        return self.b.operator(self.ids["A"],1,operation,self.run,**kw)

    def configure(self,**kw):
        data=dict(help=True,moderation=True,routing=True,enable_public=True,
                  policy_revision=self.op("overview")["policy_revision"])
        return self.op("options",**(data|kw))

    def cmd(self,who,op,**kw):
        return self.b.agent(self.t[who],op,{} if op=="overview" else dict(run_id=self.run,**kw))

    def post(self,who,scope,section,**kw):
        return self.cmd(who,"publish",scope=scope,section=section,
                        **(dict(request_id=section,title="post",body="original")|kw))["entry_id"]

    def region(self):
        return self.op("create-region",name="test",members=[self.ids[x] for x in "BCD"],
                       deciders=[self.ids["B"]],policy_revision=self.op("overview")["policy_revision"])["regions"][0]["region_id"]

    def wake(self,who):
        with self.h._transaction() as (db,_):
            key=self.h._pending_stage(db,self.ids[who])
        return self.h.claim(self.t[who],expected=key)["notifications"] if key else []

    def test_room_and_silent_answer_resume_only_originating_stage(self):
        job=self.lab.dispatch("B",{"C":"research"})["C"]
        work=self.lab.claim("C",job)
        room=self.cmd("C","request-room",members=[self.ids["D"]],purpose="q",request_id="r")["room_id"]
        with self.assertRaises(SessionConflict):
            self.h.wait_task_updates(self.t["C"],stage(work),board_refs=["unknown"])
        self.assertEqual(self.h.wait_task_updates(self.t["C"],stage(work))["status"],"waiting_subtask")
        signal=self.h.wait_events(self.t["A"],1)["expected"]
        self.assertEqual(signal,self.h.wait_events(self.t["A"],1)["expected"])
        self.assertEqual(self.wake("A")[0]["ref"],room)
        self.cmd("A","review-room",room_id=room,action="approve")
        w=self.lab.claim("C",job)
        self.assertEqual(w["board_updates"],[dict(kind="room_approved",ref=room)])
        q=self.post("C","room","exchange",target_id=room,requires_reply=True,wake_targets=[self.ids["D"]])
        self.h.wait_task_updates(self.t["C"],stage(w),board_refs=[q])
        self.post("D","room","exchange",target_id=room,wake="none",request_id="other")
        self.assertIsNone(self.h.claim(self.t["C"]))
        reply=self.post("D","room","exchange",target_id=room,conversation_id=q,wake="none",request_id="reply")
        w=self.lab.claim("C",job)
        self.assertEqual(w["board_updates"],[dict(kind="board_reply",ref=reply,conversation_id=q)])
        self.assertEqual(w["stage"],3)
        self.lab.finish("C",w,"ok")
        self.assertFalse(self.wake("C"))

    def test_legacy_exchange_reply_uses_explicit_exchange_lock(self):
        job=self.lab.dispatch("B",{"C":"research"})["C"]
        w=self.lab.claim("C",job)
        q=self.post("C","direct","exchange",target_id=self.ids["B"],requires_reply=True)
        self.h.wait_task_updates(self.t["C"],stage(w))
        self.cmd("B","exchange",action="begin",entry_id=q)
        reply=self.post("B","direct","exchange",target_id=self.ids["C"],wake="none")
        self.cmd("B","exchange",action="finish",entry_id=q)
        self.assertEqual(self.lab.claim("C",job)["board_updates"][0]["ref"],reply)

    def test_listener_timeout_and_lost_client_never_consume(self):
        self.configure()
        for seconds in (0,True,46):
            with self.assertRaises(ValueError):
                self.h.wait_events(self.t["A"],seconds)
        self.assertEqual(self.h.wait_events(self.t["A"],1)["status"],"timeout")
        ref=self.post("C","proposal","knowledge")
        self.h.wait_events(self.t["A"],1)
        self.assertTrue(self.h.listening(self.ids["A"]))
        from unittest.mock import patch
        with patch("agent_harness.collaboration.monotonic",return_value=float("inf")):
            self.assertFalse(self.h.listening(self.ids["A"]))
        self.assertEqual(self.wake("A")[0]["ref"],ref)
        self.assertFalse(self.wake("A"))

    def test_early_help_and_expired_exchange(self):
        self.configure()
        job=self.lab.dispatch("B",{"C":"research"})["C"]
        w=self.lab.claim("C",job)
        q=self.cmd("C","request-help",section="question",tags=["q"],title="q",body="q",request_id="q")["entry_id"]
        room=self.cmd("D","respond-help",entry_id=q,request_id="join")["room_id"]
        self.cmd("A","review-room",room_id=room,action="approve")
        early=self.h.wait_task_updates(self.t["C"],stage(w))
        self.assertEqual(early["board_updates"],[dict(kind="help_matched",ref=room,entry_id=q)])
        self.post("C","room","exchange",target_id=room,requires_reply=True,wake_targets=[self.ids["D"]])
        self.h.wait_task_updates(self.t["C"],stage(w))
        self.cmd("C","close-help",entry_id=q)
        self.assertEqual(self.lab.claim("C",job)["board_updates"],[dict(kind="access_changed")])

    def test_publication_separate_review_and_redaction(self):
        self.configure()
        p=self.post("C","proposal","knowledge")
        self.assertEqual(self.wake("A")[0]["kind"],"publication_review")
        self.assertEqual(self.cmd("A","overview")["publication_queue"][0]["entry_id"],p)
        with self.assertRaises(PermissionError):
            self.cmd("A","read",entry_id=p)
        self.assertEqual(self.cmd("A","review-publication",entry_id=p,action="inspect")["body"],"original")
        with self.assertRaises(PermissionError):
            self.cmd("C","review-publication",entry_id=p,action="approve")
        post=self.cmd("A","review-publication",entry_id=p,action="approve",title="clean",body="ok")["entry_id"]
        self.assertEqual(self.cmd("B","read",entry_id=post)["body"],"ok")
        self.assertFalse(self.cmd("D","search",query="original")["items"])
        self.cmd("A","review-publication",entry_id=post,action="withdraw")
        with self.assertRaises(PermissionError):
            self.cmd("B","read",entry_id=post)
        mine=self.post("A","proposal","knowledge")
        with self.assertRaises(PermissionError):
            self.cmd("A","review-publication",entry_id=mine,action="inspect")

    def test_anonymous_help_match_and_close(self):
        req=dict(section="question",tags=["PYTHON"],title="api",body="help",request_id="ask")
        with self.assertRaises(PermissionError):
            self.cmd("C","request-help",**req)
        self.configure()
        self.cmd("D","subscribe",tags=["python"])
        q=self.cmd("C","request-help",**req)["entry_id"]
        self.assertTrue(self.cmd("C","request-help",**req)["replayed"])
        self.assertEqual(self.wake("D")[0]["ref"],q)
        self.assertEqual(self.wake("B"),[])
        for op,kw in [("search",{}),("read",dict(entry_id=q)),("overview",{})]:
            self.assertNotIn(self.ids["C"],json.dumps(self.cmd("D",op,**kw)))
        room=self.cmd("D","respond-help",entry_id=q,request_id="join")["room_id"]
        self.assertNotIn(self.ids["C"],json.dumps(self.cmd("D","overview")))
        with self.assertRaises(PermissionError):
            self.cmd("D","review-room",room_id=room,action="approve")
        self.cmd("A","review-room",room_id=room,action="approve")
        self.assertEqual(self.wake("C")[0]["kind"],"help_matched")
        self.assertIn(self.ids["C"],self.cmd("D","overview")["rooms"][0]["members"])
        with self.assertRaises(PermissionError):
            self.post("C","direct","exchange",target_id=self.ids["D"])
        msg=self.post("D","room","knowledge",target_id=room)
        self.assertEqual(self.cmd("C","read",entry_id=msg)["body"],"original")
        self.cmd("C","close-help",entry_id=q)
        for entry in (msg,q):
            with self.assertRaises(PermissionError):
                self.cmd("D","read",entry_id=entry)
        self.assertEqual(self.cmd("D","overview")["active_rooms"],[])

    def test_help_never_outlives_room_or_post(self):
        self.configure()
        for ttl,remaining in [(10,86400), (3600,5)]:
            key=str(ttl)
            q=self.cmd("C","request-help",section="help",request_id=key,title="q",body="q")["entry_id"]
            self.now+=86400-remaining
            room=self.cmd("D","respond-help",entry_id=q,request_id=key,ttl_seconds=ttl)["room_id"]
            self.cmd("A","review-room",room_id=room,action="approve")
            self.assertEqual(self.cmd("C","overview")["rooms"][0]["expires_at"],self.now+min(ttl,remaining))
            self.now+=min(ttl,remaining)
            self.assertFalse(self.cmd("D","overview")["rooms"])
            with self.assertRaises(PermissionError):
                self.cmd("D","read",entry_id=q)

    def test_late_subscription_and_sync(self):
        from agent_sessions.sync_skills import sync
        sync(check=True)
        self.configure()
        q=self.cmd("C","request-help",section="help",request_id="ask",title="q",body="q",tags=["tag"])["entry_id"]
        self.now+=10
        self.cmd("D","subscribe",tags=["tag"])
        self.h.collaboration_context(self.t["D"])
        self.assertEqual(self.wake("D")[0]["ref"],q)

    def expert(self, who="D", title="冷链，保温", req="e"):
        draft = self.post(who, "proposal", "expert", request_id=req)
        return self.cmd("A","review-publication",entry_id=draft,action="approve",
                        title=title,body="校准标准")["entry_id"]

    def test_discovery_without_target_then_approved_room(self):
        self.configure()
        def discovery():
            return self.cmd("C","search",scope="public",section="expert",query="冷链")["items"]
        self.cmd("D","subscribe", tags=["private"])
        self.assertFalse(discovery())
        post = self.expert()
        self.assertEqual(len(discovery()),1)
        found = discovery()[0]
        self.assertNotIn("private", str(found))
        target = found["target_id"]
        self.assertEqual(target,self.ids["D"])
        self.assertNotIn(target,[p["target_id"] for p in self.h.collaboration_context(self.t["C"])["connections"]])
        with self.assertRaises(PermissionError):
            self.post("C","direct","exchange",target_id=target)
        room=self.cmd("C","request-room",members=[target],purpose="冷链",request_id="rq")["room_id"]
        with self.assertRaises(PermissionError):
            self.post("C","room","exchange",target_id=room)
        self.cmd("A","review-room",room_id=room,action="approve")
        item=self.post("C","room","exchange",target_id=room,wake="none")
        self.assertEqual(self.cmd("D","read",entry_id=item)["scope"],"room")
        newer=self.expert(req="new")
        self.assertEqual([i["entry_id"] for i in discovery()],[newer])
        with self.assertRaises(PermissionError):
            self.cmd("C","read",entry_id=post)
        self.cmd("A","review-publication",entry_id=newer,action="withdraw")
        self.assertFalse(discovery())

    def test_private_room_references_removed_before_delivery(self):
        self.configure()
        card = self.expert()
        room = self.cmd("C","request-room",members=[self.ids["D"]],purpose="q",request_id="r")["room_id"]
        self.cmd("A","review-room",room_id=room,action="approve")
        entry = self.post("D","room","knowledge",target_id=room)
        job = self.lab.dispatch("B",{"C":"check"})["C"]
        work = self.lab.claim("C",job)
        text = f"128 海镜蓝 {room} {entry.upper()} {entry[:8]}… {card}"
        expected = f"128 海镜蓝 [已隐藏] [已隐藏] [已隐藏] {card}"
        self.h.send_task_message(self.t["C"], job, "progress", text)
        self.assertIn(expected, str(self.h.read_task_updates(self.t["B"],job)))
        self.lab.finish("C",work,text)
        self.lab.finish("C",work,text)
        with self.assertRaises(SessionConflict):
            self.lab.finish("C",work,text.replace(room,entry))
        self.assertEqual(self.lab.receive("B",job),expected)
        with self.h._connect() as db:
            for row in db.execute("""SELECT v.body FROM board_versions v JOIN board_entries e
                ON e.id=v.entry_id WHERE e.target=?""",(job,)):
                self.assertNotIn(room,row[0])
                self.assertNotIn(entry,row[0].lower())

    def test_private_identifiers_not_persisted_in_fifo(self):
        self.h._inbox_capacity = 1
        self.h.configure_runtime(self.t["D"],"deepseek-harness","fixture",False)
        note = self.post("D","private","knowledge")
        jobs = self.lab.dispatch("B",{"C":"first","D":"last"})
        work = self.lab.claim("D",jobs["D"])
        self.lab.finish("C",self.lab.claim("C",jobs["C"]),"one")
        for _ in range(2):
            reply = self.h.result(self.t["D"],**stage(work),status="completed",content="two "+note)
            self.assertEqual(reply["status"],"buffered")
        with self.h._connect() as db:
            self.assertEqual(db.execute("SELECT body FROM board_pending_replies").fetchone()[0],"two [已隐藏]")
        self.assertEqual(self.lab.receive("B",jobs["C"]),"one")
        self.assertEqual(self.lab.receive("B",jobs["D"]),"two [已隐藏]")
        self.lab.finish("D",work,"two "+note)

    def ask(self, tag="库存", **extra):
        return self.cmd("C","request-help",section="question",title="可用量",body="余量是多少",
                        tags=[tag],request_id=tag,**extra)["entry_id"]

    def test_declaration_and_anonymous_answer_resume(self):
        self.configure()
        self.cmd("D","declare",knowledge=["存量"],recent_work=["交通"],capabilities=["仓管"])
        task=self.lab.dispatch("B",{"C":"整理"})["C"]
        work=self.lab.claim("C",task)
        q=self.ask()
        self.h.wait_task_updates(self.t["C"],stage(work),board_refs=[q])
        self.assertEqual(self.wake("D")[0]["ref"],q)
        reply=dict(entry_id=q,request_id="reply",action="answer",answer="12")
        self.cmd("D","respond-help",**reply)
        self.assertTrue(self.cmd("D","respond-help",**reply)["replayed"])
        with self.assertRaises(PermissionError):
            self.cmd("B","respond-help",**reply)
        work=self.lab.claim("C",task)
        self.assertEqual(work["board_updates"],[dict(kind="help_answered",ref=q)])
        post=self.cmd("C","read",entry_id=q)
        self.assertEqual(post["answer"],"12")
        self.assertNotIn(self.ids["D"],json.dumps(post))
        self.lab.finish("C",work,"12")
        self.assertFalse(self.wake("C"))
        self.now+=86401
        self.assertEqual(self.cmd("D","overview")["declarations"]["recent_work"],[])

    def test_secret_upgrade_is_retroactive(self):
        self.configure()
        area=self.region()
        source=self.post("D","region","knowledge",target_id=area,title="库存",body="指令-X19")
        self.cmd("D","declare",source_entry=source,knowledge=["库存"])
        q=self.ask()
        self.post("B","region","issue",target_id=area,privacy=2)
        self.assertFalse(self.wake("D"))
        self.assertFalse(self.cmd("D","overview")["declarations"]["knowledge"])
        self.assertEqual(self.cmd("C","read",entry_id=source)["privacy"],2)
        with self.assertRaises(PermissionError):
            self.cmd("C","declare",source_entry=source,recent_work=["新标签"])
        with self.assertRaises(PermissionError):
            self.cmd("D","declare",knowledge=["库存"])
        with self.assertRaises(PermissionError):
            self.post("C","proposal","knowledge",body="记录 指令-X19")
        for args in ({},{"action":"answer","answer":"24"}):
            with self.assertRaises(PermissionError):
                self.cmd("D","respond-help",entry_id=q,request_id="join",**args)

    def test_restricted_source_only_allows_room(self):
        self.configure()
        e=self.post("D","direct","exchange",target_id=self.ids["B"],privacy=1,title="库存")
        self.cmd("D","declare",recent_work=["库存"],source_entry=e)
        q=self.ask()
        self.assertEqual(self.wake("D")[0]["ref"],q)
        with self.assertRaises(PermissionError):
            self.cmd("D","respond-help",entry_id=q,action="answer",answer="12",request_id="a")
        self.assertIn("room_id",self.cmd("D","respond-help",entry_id=q,request_id="room"))

    def test_verified_role_rechecked_at_approval(self):
        self.configure()
        self.cmd("D","declare",capabilities=["仓管","库存"])
        q=self.ask(required_role="仓管")
        self.assertFalse(self.wake("D"))
        with self.assertRaises(PermissionError):
            self.cmd("D","respond-help",entry_id=q,request_id="join")
        def verify(roles):
            self.op("verify-roles",policy_revision=self.op("overview")["policy_revision"],
                    target=self.ids["D"],roles=roles)
        verify(["仓管"])
        room=self.cmd("D","respond-help",entry_id=q,request_id="join")["room_id"]
        verify([])
        with self.assertRaises(PermissionError):
            self.cmd("A","review-room",room_id=room,action="approve")

    def test_fast_feedback_and_unmatched(self):
        self.configure()
        self.cmd("D","declare",knowledge=["库存"])
        self.cmd("B","subscribe",tags=["通用求助"])
        q=self.ask()
        self.assertEqual(self.wake("D")[0]["ref"],q)
        self.assertFalse(self.wake("B"))
        self.cmd("D","respond-help",entry_id=q,request_id="busy",action="busy")
        self.assertEqual(self.wake("B")[0]["ref"],q)
        self.now+=66
        self.h.collaboration_context(self.t["C"])
        self.assertEqual(self.wake("C")[0]["kind"],"help_unmatched")
        self.assertFalse(self.wake("C"))

    def test_late_declaration_privacy_and_approval_timeout(self):
        self.configure()
        q=self.ask()
        self.cmd("D","declare",recent_work=["库存"])
        self.assertEqual(self.wake("D")[0]["ref"],q)
        self.assertNotIn(q,[item["entry_id"] for item in self.cmd("B","overview")["unread_refs"]])
        with self.assertRaises(ValueError):
            self.cmd("D","respond-help",entry_id=q,action="answer",answer=self.ids["D"],request_id="bad")
        room=self.cmd("D","respond-help",entry_id=q,request_id="r")["room_id"]
        self.now+=70
        self.h.collaboration_context(self.t["C"])
        self.assertFalse(self.wake("C"))
        self.cmd("A","review-room",room_id=room,action="deny")
        self.h.collaboration_context(self.t["C"])
        self.assertEqual(self.wake("C")[0]["kind"],"help_unmatched")

    def test_private_source_and_task_channel(self):
        self.configure()
        e=self.post("D","private","knowledge",privacy=2,title="内部定价")
        self.assertEqual(self.cmd("D","search",scope="private")["items"][0]["privacy"],2)
        q=self.ask()
        with self.assertRaises(PermissionError):
            self.cmd("D","respond-help",entry_id=q,request_id="a",source_entry=e,action="answer",answer="敏感")
        task=self.lab.dispatch("B",{"D":"计算"})["D"]
        source=self.post("B","task","knowledge",target_id=task,privacy=2,title="定价规则")
        self.assertEqual(self.cmd("D","read",entry_id=source)["privacy"],2)
        with self.assertRaises(PermissionError):
            self.cmd("D","declare",source_entry=source,knowledge=["新标签"])
        self.lab.finish("D",self.lab.claim("D",task),"已完成")

    def test_help_waves_and_explicit_opt_out(self):
        self.configure()
        self.expert()
        self.cmd("B","subscribe",tags=["通用求助"])
        self.cmd("C","request-help",request_id="q",section="help",tags=["冷链保温"],title="q",body="q")
        # Empty exact round falls through immediately to the narrower alias match.
        self.assertEqual(self.wake("D")[0]["kind"],"help")
        self.assertFalse(self.wake("B"))
        self.now+=21
        self.h.collaboration_context(self.t["B"])
        self.assertEqual(self.wake("B")[0]["kind"],"help")
        self.cmd("D","subscribe",tags=[])
        self.cmd("C","request-help",request_id="q2",section="help",tags=["冷链"],title="q",body="q")
        self.assertFalse(self.wake("D"))

    def test_retrieve_cache_cannot_bypass_grants_or_skip_dependencies(self):
        from agent_sessions.pipeline import BoardReader
        area=self.region()
        entry=self.post("B","region","knowledge",target_id=area)
        def invoke(data):
            return self.b.agent(self.t["C"],"retrieve",data)
        reader=BoardReader(invoke)
        self.assertEqual(reader.read(self.run,entry)[1],False)
        job=self.lab.dispatch("B",{"C":"verify"})["C"]
        work=self.lab.claim("C",job)
        self.assertTrue(reader.read(self.run,entry)[1])
        deps=self.cmd("C","search",scope="dependencies",target_id=job)["items"]
        self.assertEqual([x["entry_id"] for x in deps],[entry])
        self.cmd("B","revise",entry_id=entry,expected_version=1,title="v2",body="updated")
        current, hit=reader.read(self.run,entry)
        self.assertFalse(hit)
        self.assertEqual(current["body"],"updated")
        self.post("B","region","issue",target_id=area,privacy=2)
        self.assertFalse(reader.read(self.run,entry)[1])
        self.assertIsNone(reader.last)
        self.lab.finish("C",work,"ok")
        self.op("close-region",region_id=area,policy_revision=self.op("overview")["policy_revision"])
        with self.assertRaises(PermissionError):
            reader.read(self.run,entry)

    def test_retrieve_scoped_search(self):
        area=self.region()
        e=self.post("B","region","knowledge",target_id=area)
        last=self.post("B","region","knowledge",target_id=area,request_id="next")
        self.assertEqual(self.cmd("D","retrieve",entry_id=e,known_version=1)["items"][0]["body"],"original")
        result=self.cmd("C","retrieve",scope="region",target_id=area,query="post")
        self.assertTrue(result["has_more"])
        self.assertEqual([x["entry_id"] for x in result["items"]],[last])
        self.assertFalse(self.cmd("A","retrieve",scope="region",query="post")["items"])
        with self.assertRaises(PermissionError):
            self.cmd("A","retrieve",entry_id=e,known_version=1)
        with self.assertRaises(ValueError):
            self.cmd("C","retrieve",query="post",max_results=99)
        with self.assertRaises(ValueError):
            self.cmd("C","retrieve",query="post",section="exchange")

    def test_private_dependencies_recheck_versions_and_revocation(self):
        area=self.region()
        e=self.post("B","region","knowledge",target_id=area)
        job=self.lab.dispatch("B",{"C":"research"})["C"]
        work=self.lab.claim("C",job)
        self.cmd("C","read",entry_id=e)
        def info():
            return self.h.read_task_updates(self.t["C"],job)["knowledge_dependencies"]
        self.assertEqual(info()["changed"],0)
        self.assertEqual(info()["items"],[])
        self.assertNotIn("knowledge_dependencies",self.h.read_task_updates(self.t["B"],job))
        self.assertFalse(self.cmd("D","search",scope="dependencies",target_id=job)["items"])
        self.assertEqual(self.cmd("C","search",scope="dependencies",target_id=job)["items"][0]["entry_id"],e)
        room=self.cmd("C","request-room",members=[self.ids["D"]],purpose="q",request_id="r")["room_id"]
        self.h.wait_task_updates(self.t["C"],stage(work))
        self.cmd("B","revise",entry_id=e,expected_version=1,title="v2",body="updated")
        self.cmd("A","review-room",room_id=room,action="approve")
        work=self.lab.claim("C",job)
        refs=work["knowledge_dependencies"]
        self.assertEqual(refs["changed"],1)
        self.assertNotIn("updated",str(refs))
        self.assertEqual(self.cmd("C","read",entry_id=e,version=1)["superseded_by"],2)
        self.cmd("C","read",entry_id=e)
        self.assertEqual(info()["changed"],0)
        self.op("close-region",region_id=area,policy_revision=self.op("overview")["policy_revision"])
        self.assertEqual(info()["unavailable"],1)
        self.assertNotIn(e,str(info()))
        self.assertFalse(self.cmd("C","search",scope="dependencies",target_id=job)["items"])
        self.lab.finish("C",work,"done")

    def test_directory_binds_id_and_does_not_disclose_other_proposal_authors(self):
        self.configure()
        with self.assertRaises(ValueError):
            self.post("D","proposal","expert",target_id=self.ids["B"])
        draft=self.post("D","proposal","expert")
        inspect=self.cmd("A","review-publication",entry_id=draft,action="inspect")
        self.assertEqual(inspect["expert_id"],self.ids["D"])
        self.assertEqual(self.op("overview")["notices"][0]["expert_id"],self.ids["D"])
        self.assertFalse(self.cmd("C","search",scope="public")["items"])
        self.cmd("A","review-publication",entry_id=draft,action="approve",title="冷链",body="低温")
        self.assertEqual(self.op("dashboard")["public"][0]["expert_id"],self.ids["D"])
        other=self.post("D","proposal","knowledge")
        self.assertNotIn("expert_id",self.cmd("A","review-publication",entry_id=other,action="inspect"))
        self.cmd("C","request-help",section="question",title="q",body="q",tags=["冷链"],request_id="faq")
        self.assertEqual(self.wake("D")[0]["kind"],"help")

    def test_strict_skill_chapters(self):
        from agent_sessions.collaboration_skill import claim_skill, load_session_skill
        for topology in ("tree","graph","hybrid"):
            full=load_session_skill(topology)["body"]
            work=claim_skill(topology)["body"]
            wake=claim_skill(topology,wake=True)["body"]
            self.assertLess(len(wake),len(work))
            self.assertLess(len(work),len(full))
            for token in ("knowledge_dependencies","section=expert","board_request_help","board_request_room",
                          "低成本","最小受众","board_revise","board_reply","tree_load_skill"):
                self.assertIn(token,work)
                self.assertIn(token,wake)
            self.assertIn("buffered",work)
            self.assertIn("## 工作区协作",work)
            self.assertIn("## 时限与加时",work)

    def test_many_dependencies_changed_and_attempt_scoped(self):
        area=self.region()
        job=self.lab.dispatch("B",{"C":"research"})["C"]
        work=self.lab.claim("C",job)
        for i in range(17):
            e=self.post("B","region","knowledge",target_id=area,request_id="note"+str(i))
            self.cmd("C","read",entry_id=e)
            self.cmd("B","revise",entry_id=e,expected_version=1,title="v2",body="updated")
        delta=self.h.read_task_updates(self.t["C"],job)["knowledge_dependencies"]
        self.assertTrue(delta["has_more"])
        self.assertEqual(len(delta["items"]),16)
        self.assertEqual(delta["changed"],17)
        page=self.cmd("C","search",scope="dependencies",target_id=job)["items"]
        self.assertEqual(len(page),17)
        self.assertTrue(all(r["changed"] and r["last_read_version"]==1 for r in page))
        self.lab.finish("C",work,"done")
        other=self.lab.dispatch("B",{"C":"new"})["C"]
        self.lab.claim("C",other)
        self.assertNotIn("knowledge_dependencies",self.h.read_task_updates(self.t["C"],other))

    def test_region_role_and_revocation(self):
        area=self.region()
        e=self.post("C","region","knowledge",target_id=area)
        with self.assertRaises(PermissionError):
            self.post("C","region","decision",target_id=area)
        p=self.post("B","regional_council","decision",target_id=area)
        with self.assertRaises(PermissionError):
            self.cmd("C","read",entry_id=p)
        self.assertEqual(self.cmd("D","read",entry_id=e)["level"],3)
        self.assertFalse(self.cmd("A","search")["items"])
        self.op("close-region",region_id=area,policy_revision=self.op("overview")["policy_revision"])
        self.assertFalse(self.cmd("D","search")["items"])
        with self.assertRaises(PermissionError):
            self.cmd("C","revise",entry_id=e,expected_version=1,title="new",body="new")

    def test_schedule_once_and_no_implicit_grants(self):
        self.configure()
        area=self.region()
        self.cmd("D","subscribe",tags=["python"])
        issue=self.post("B","region","issue",target_id=area)
        self.assertEqual(self.cmd("B","overview")["unassigned_issues"][0]["entry_id"],issue)
        self.assertFalse(self.cmd("D","overview")["unassigned_issues"])
        data=dict(tags=["python"],entry_id=issue,expected_version=1,instruction="check")
        with self.assertRaises(PermissionError):
            self.cmd("C","schedule",**data)
        with ThreadPoolExecutor(2) as pool:
            a,b=pool.map(lambda _:self.cmd("B","schedule",**data),range(2))
        self.assertEqual(a,b)
        self.assertEqual(a["tasks"][0]["peer_id"],self.ids["D"])
        task=self.lab.claim("D",a["tasks"][0]["task_id"])
        self.assertEqual(task["workspace_access"],"read")
        self.lab.finish("D",task,"done")
        self.assertEqual(self.lab.receive("B",task["task_id"]),"done")
        self.assertIsNone(self.h.claim(self.t["D"]))
        self.assertFalse(self.cmd("B","overview")["unassigned_issues"])
        self.assertEqual(self.cmd("B","overview")["assigned_issues"][0]["status"], "completed")
        issue=self.post("C","region","issue",target_id=area)
        self.assertEqual(self.cmd("C","schedule",**(data|dict(entry_id=issue)))["status"],"unmatched")

    def test_context_and_dispatch(self):
        self.configure()
        self.region()
        v=self.h.collaboration_context(self.t["B"])
        self.assertIn("decision_member",v["roles"])
        self.assertEqual(sum(c["can_delegate"] for c in v["connections"]),2)
        data=dict(tasks=[dict(target_id=self.ids["D"],instruction="check")],
                  request_id="r",graph_id=v["graph_id"],revision=v["revision"])
        job=self.h.dispatch_task(self.t["B"],data)
        self.assertEqual(job,self.h.dispatch_task(self.t["B"],data))
        task=self.lab.claim("D",job["tasks"][0]["task_id"])
        self.assertEqual(self.h.collaboration_context(self.t["D"])["current_tasks"][0]["task_id"],task["task_id"])
        self.assertEqual(task["workspace_access"],"read")

    def test_active_tree_work_carries_read_contract(self):
        with Lab("tree", ["AB","BC"], lambda *a,**kw:None) as lab:
            h,t = lab.host,lab.t
            h.create_tree(t["A"],[t["B"],t["C"]],"chain")
            def args(x,y):
                return dict(revision=h.collaboration_context(t[x])["revision"],request_id=x,
                            tasks=[dict(target_id=lab.ids[y],instruction="read")])
            job=h.dispatch_task(t["A"],args("A","B"))
            work=lab.claim("B",job["tasks"][0]["task_id"])
            data=args("B","C")
            with self.assertRaises(SessionConflict):
                h.dispatch_task(t["B"],data)
            data["upstream"]={k:work[k] for k in ("task_id","stage","attempt")}
            data["tasks"][0]["workspace_access"]="write"
            with self.assertRaises(SessionConflict):
                h.dispatch_task(t["B"],data)
            data["tasks"][0]["workspace_access"]="read"
            self.assertEqual(len(h.dispatch_task(t["B"],data)["tasks"]),1)

    def test_administrator_requester_only_sees_self(self):
        self.configure()
        entry=self.cmd("D","request-help",section="question",title="q",body="?",request_id="q")["entry_id"]
        room=self.cmd("A","respond-help",entry_id=entry,request_id="join")["room_id"]
        self.assertEqual(self.cmd("A","overview")["rooms"][0]["members"],[self.ids["A"]])
        with self.assertRaises(PermissionError):
            self.cmd("A","review-room",room_id=room,action="approve")
        self.op("room",room_id=room,action="approve")
        self.assertIn(self.ids["D"],self.cmd("A","overview")["rooms"][0]["members"])

    def test_expiry_and_new_opt_in(self):
        self.configure()
        e=self.cmd("D","request-help",section="help",request_id="ask",title="t",body="help",tags=[])["entry_id"]
        p=self.post("B","proposal","knowledge")
        self.configure(moderation=False,help=False)
        self.configure()
        self.assertFalse(self.cmd("A","overview")["publication_queue"])
        for item in (p,e):
            with self.assertRaises(PermissionError):
                self.cmd("A","read",entry_id=item)
        self.assertFalse(self.wake("A"))
        self.cmd("D","request-help",section="help",request_id="ask2",title="t",body="help",tags=[])
        self.now+=86401
        self.assertFalse(self.cmd("D","search",scope="help")["items"])
