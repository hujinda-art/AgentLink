"""Strict board contracts on a real database with a controllable host clock."""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agent_harness.core import Store
from agent_harness.sessions import SessionExchange, SessionConflict, DispatchRequestConflict, TopologyChanged


class StrictBoardTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())) / "local.db")
        self.restart()
        nodes = {name: self.h.register(name) for name in "ABCDEFG"}
        self.ids = {name: n["session_id"] for name, n in nodes.items()}
        self.t = {name: n["token"] for name, n in nodes.items()}
        self.links = [{"parent_id": self.ids[p], "child_id": self.ids[c]} for p, c in ("AB", "BC", "AD", "DE")]
        g = self.h.create_graph(self.t["A"], [self.t[k] for k in "BCDEF"], "custom", [], self.ids["A"],
                                topology="hybrid", links=self.links)
        self.gid = g["graph_id"]
        self.rev = 1
        self.run = None
        self.counter = 0

    def restart(self):
        self.h = SessionExchange(self.store.connect, stage_timeout=60, clock=lambda: self.now)
        self.h.recover_unfinished()

    def operator(self, op, **kw):
        return self.h.board.operator(self.ids["A"], self.rev, op, self.run, **kw)

    def start(self, **kw):
        view = self.operator("open", **kw)
        self.run = view["run_id"]
        return view

    def cmd(self, actor, op, **kw):
        return self.h.board.agent(self.t[actor], op, {} if op == "overview" else {"run_id": self.run, **kw})

    def publish(self, actor, scope, section="knowledge", **kw):
        self.counter += 1
        return self.cmd(actor, "publish", **dict({"title": "hidden-title", "body": "hidden-body",
                        "scope": scope, "section": section, "request_id": str(self.counter)}, **kw))["entry_id"]

    def search(self, actor, **kw):
        return self.cmd(actor, "search", **kw)["items"]

    def assert_hidden(self, actor, obj):
        for op in ("read", "revise"):
            with self.assertRaises(PermissionError):
                self.cmd(actor, op, entry_id=obj)
        self.assertNotIn(obj, [r["entry_id"] for r in self.search(actor)])
        self.assertNotIn(obj, json.dumps(self.cmd(actor, "overview")))

    def request(self, key="room", targets="DE"):
        return self.cmd("C", "request-room", members=[self.ids[x] for x in targets],
                        purpose="接口确认", ttl_seconds=120, request_id=key)["room_id"]

    def delegate(self, sender="B", child="C"):
        return self.h.graph.request(self.t[sender], [{"peer_id": self.ids[child],
            "instruction": "secret instruction", "context": "secret context"}], self.gid, 1,
            sender + child)["tasks"][0]["task_id"]

    def test_default_isolation_for_all_sections(self):
        self.assertEqual(self.cmd("A", "overview"), {"mode": "off"})
        self.start()
        self.assertFalse(self.cmd("A", "overview")["allow_public"])
        for section in ("knowledge", "deliverable", "issue"):
            private = self.publish("C", "private", section)
            for actor in "ABDE":
                self.assert_hidden(actor, private)
            self.assertEqual(self.cmd("C", "read", entry_id=private)["body"], "hidden-body")
        self.assertEqual(self.search("A", query="hidden"), [])
        self.assertEqual(self.cmd("A", "overview")["unread"], 0)
        for scope in ("public", "L4", "project", "proposal", "council"):
            with self.assertRaises(PermissionError):
                self.publish("A", scope)
        with self.assertRaises(ValueError):
            self.publish("C", "private", readers=[self.ids["D"]])
        with self.assertRaises(TopologyChanged):
            self.cmd("G", "search")
        with self.assertRaises(PermissionError):
            self.h.board.agent("invalid", "overview", {})
        self.assertNotIn("task_counts", self.cmd("B", "overview"))
        self.assertNotIn("hidden", json.dumps(self.operator("overview")))

    def test_room_is_a_temporary_exception_only(self):
        self.start(admin_id=self.ids["F"])
        room = self.request()
        self.assertEqual(room, self.request())
        with self.assertRaises(DispatchRequestConflict):
            self.request(targets="E")
        self.assertEqual(self.cmd("F", "overview")["pending_rooms"], 1)
        self.assertEqual(self.cmd("D", "overview")["rooms"], [])
        for actor in "ABCD":
            with self.assertRaises(PermissionError):
                self.cmd(actor, "review-room", room_id=room, action="approve")
        with self.assertRaises(PermissionError):
            self.publish("C", "room", "exchange", target_id=room)
        self.cmd("F", "review-room", room_id=room, action="approve")
        with self.assertRaises(SessionConflict):
            self.cmd("F", "review-room", room_id=room, action="approve")
        entry = self.publish("C", "room", "exchange", target_id=room)
        self.assertEqual(self.cmd("D", "overview")["unread"], 1)
        self.assertEqual(self.search("D", target_id=room)[0]["entry_id"], entry)
        self.assertEqual(self.cmd("D", "read", entry_id=entry)["level"], 2)
        self.assertEqual(self.cmd("D", "overview")["unread"], 0)
        for actor in "ABF":
            self.assert_hidden(actor, entry)
            with self.assertRaises(PermissionError):
                self.publish(actor, "room", "issue", target_id=room)
        with self.assertRaises(PermissionError):
            self.delegate("C", "D")
        with self.assertRaises(PermissionError):
            self.h.graph.send(self.t["C"], self.gid, 1, "msg", "test", peer_id=self.ids["D"])
        with self.assertRaises(PermissionError):
            self.publish("C", "direct", "exchange", target_id=self.ids["D"])
        self.assertEqual(self.h.tree(self.t["F"])["revision"], 1)
        self.restart()
        self.assertEqual(self.cmd("E", "read", entry_id=entry)["body"], "hidden-body")
        self.now += 120
        for actor in "CDE":
            self.assert_hidden(actor, entry)
            self.assertEqual(self.cmd(actor, "overview")["rooms"], [])
            self.assertEqual(self.cmd(actor, "overview")["unread"], 0)

    def test_no_self_approval_and_revocation(self):
        self.start(admin_id=self.ids["F"])
        room = self.request(targets="F")
        with self.assertRaises(PermissionError):
            self.cmd("F", "review-room", room_id=room, action="approve")
        self.operator("room", room_id=room, action="approve")
        entry = self.publish("C", "room", "issue", target_id=room)
        self.operator("room", room_id=room, action="revoke")
        self.assert_hidden("F", entry)
        self.assert_hidden("C", entry)
        with self.assertRaises(PermissionError):
            self.publish("C", "room", "exchange", target_id=room)
        for targets in ("C", "DG", "DD"):
            with self.assertRaises(ValueError):
                self.request(key=targets, targets=targets)
        late = self.request("late")
        self.now += 3600
        with self.assertRaises(SessionConflict):
            self.operator("room", room_id=late, action="approve")

    def test_subtree_is_intersected_with_explicit_roles(self):
        with self.assertRaises(ValueError):
            self.start(council_root=self.ids["B"], council=[self.ids["B"], self.ids["E"]])
        self.start(council_root=self.ids["A"], council=[self.ids["A"], self.ids["C"]])
        obj = self.publish("C", "council", "decision")
        self.assertEqual(self.cmd("A", "read", entry_id=obj)["level"], 3)
        self.assert_hidden("B", obj)
        with self.assertRaises(PermissionError):
            self.publish("B", "council", "decision")
        with self.assertRaises(PermissionError):
            self.publish("B", "room", "decision", target_id="room")
        with self.assertRaises(PermissionError):
            self.cmd("A", "revise", entry_id=obj, expected_version=1, title="t", body="b")
        def edit(i):
            try:
                return self.cmd("C", "revise", entry_id=obj, expected_version=1, title="t", body=str(i))["version"]
            except SessionConflict:
                return None
        with ThreadPoolExecutor(max_workers=3) as pool:
            self.assertEqual(list(pool.map(edit, range(3))).count(2), 1)
        self.assertEqual(self.cmd("A", "read", entry_id=obj, version=1)["body"], "hidden-body")
        self.assertEqual(self.cmd("A", "overview")["unread"], 1)
        self.assertEqual(self.cmd("A", "read", entry_id=obj)["version"], 2)

    def test_l4_publication_never_promotes_original(self):
        self.start(admin_id=self.ids["F"], allow_public=True,
                   council_root=self.ids["B"], council=[self.ids["B"], self.ids["C"]])
        with self.assertRaises(PermissionError):
            self.publish("A", "proposal", "decision")
        with self.assertRaises(PermissionError):
            self.publish("F", "proposal", "issue")
        for section in ("knowledge", "decision", "deliverable"):
            draft = self.publish("C", "proposal", section)
            self.assert_hidden("F", draft)
            with self.assertRaises(PermissionError):
                self.publish("F", "public", section)
            with self.assertRaises(ValueError):
                self.cmd("F", "proposal", entry_id=draft, action="approve")
            with self.assertRaises(ValueError):
                self.operator("proposal", entry_id=draft, action="approve")
            self.operator("proposal", entry_id=draft, action="approve", title="public", body="approved summary")
            self.assert_hidden("B", draft)
            row = self.search("B", section=section)[0]
            self.assertEqual(row["level"], 4)
            public = self.cmd("B", "read", entry_id=row["entry_id"])
            self.assertEqual(public["body"], "approved summary")
            self.assertIsNone(public["author"])
            self.assertIsNone(public["target_id"])
            self.assertNotIn("hidden", json.dumps(public))
            self.assertEqual(self.search("B", query="hidden"), [])
            with self.assertRaises(SessionConflict):
                self.operator("proposal", entry_id=draft, action="approve", title="t", body="b")
            self.operator("withdraw", entry_id=row["entry_id"])
            self.assert_hidden("B", row["entry_id"])
        self.assertNotIn("task_counts", self.cmd("F", "overview"))

    def test_l4_task_counts_exclude_history_and_private_fields(self):
        self.delegate("A", "D")
        self.start(allow_status=True)
        self.assertEqual(self.cmd("E", "overview")["task_counts"], {})
        task_id = self.delegate()
        self.assertEqual(self.cmd("E", "overview")["task_counts"], {"waiting": 1})
        task = self.h.claim(self.t["C"])
        self.assertEqual(task["instruction"], "secret instruction")
        self.assertEqual(task["board"]["run_id"], self.run)
        result = self.cmd("E", "overview")
        self.assertEqual(result["task_counts"], {"running": 1})
        self.assertNotIn(task_id, json.dumps(result))
        self.assertNotIn("secret", json.dumps(result))
        self.assertEqual(self.search("A"), [])
        item = self.publish("C", "task", "deliverable", target_id=task_id)
        self.assert_hidden("A", item)
        self.assertEqual(self.cmd("B", "read", entry_id=item)["level"], 1)
        with self.assertRaises(PermissionError):
            self.publish("A", "task", "issue", target_id=task_id)
        self.h.result(self.t["C"], task_id, 1, "completed", "secret result", stage=1)
        self.assertEqual(self.cmd("E", "overview")["task_counts"], {"completed": 1})
        self.assertEqual(self.search("E"), [])

    def test_private_transport_and_durable_body(self):
        self.start()
        task_id = self.delegate()
        event = self.h.snapshot(self.t["C"])["events"][-1]
        ref = event["content"]["entry_id"]
        self.assertEqual(event["content"], {"entry_id": ref})
        self.assertEqual(self.h.snapshot(self.t["B"])["events"][-1]["content"], event["content"])
        self.assert_hidden("F", ref)
        self.restart()
        self.assertEqual(self.h.claim(self.t["C"])["context"], "secret context")
        self.h.send_task_message(self.t["C"], task_id, "question", "secret question")
        self.assertEqual(self.h.read_task_updates(self.t["B"], task_id)["updates"][-1]["content"]["text"], "secret question")
        self.h.result(self.t["C"], task_id, 1, "completed", "secret answer", stage=1)
        reply = self.h.snapshot(self.t["B"])["events"][-1]["content"]["entry_id"]
        self.restart()
        self.assertEqual(self.h.task_status(self.t["B"], task_id, True)["result"]["output"], "secret answer")
        with self.store.connect() as db:
            for payload, in db.execute("SELECT body FROM agent_payloads"):
                self.assertNotIn("secret", payload)
        self.now += 1800
        self.h.prune_payloads()
        self.restart()
        self.assertEqual(self.cmd("B", "read", entry_id=reply)["body"]["output"], "secret answer")
        self.assert_hidden("D", reply)

    def test_direct_and_legacy_graph_mail(self):
        self.start()
        item = self.publish("C", "direct", "exchange", target_id=self.ids["B"])
        self.assert_hidden("A", item)
        self.h.graph.send(self.t["B"], self.gid, 1, "m", "private", peer_id=self.ids["C"])
        self.restart()
        event = self.h.snapshot(self.t["C"])["events"][-1]
        self.assertNotIn("private", json.dumps(event))
        self.assertEqual(self.h.graph.read_messages(self.t["C"])["messages"][0]["text"], "private")
        self.assert_hidden("F", event["content"]["entry_id"])
        self.operator("close")
        self.assertEqual(self.h.graph.read_messages(self.t["C"])["messages"], [])

    def change(self, source, target, kind, reviewer="F"):
        self.counter += 1
        request = self.cmd(source, "request-change", target_id=self.ids[target], kind=kind,
                           purpose="接口核对", request_id=str(self.counter))
        return self.cmd(reviewer, "review-change", change_id=request["change_id"], action="approve")

    def test_local_revision_preserves_unrelated_permissions(self):
        self.start(allow_status=True, allow_public=True, admin_id=self.ids["F"],
                   council_root=self.ids["A"], council=[self.ids[k] for k in "ACE"])
        room = self.request()
        self.cmd("F", "review-room", room_id=room, action="approve")
        item = self.publish("C", "room", "knowledge", target_id=room)
        decision = self.publish("C", "council", "decision")
        old = self.cmd("A", "overview")
        with self.assertRaises(PermissionError):
            self.h.configure_graph(self.t["A"], "custom", [], 1, graph_id=self.gid, links=self.links[:-1])
        direct = self.publish("E", "direct", "exchange", target_id=self.ids["D"])
        self.change("D", "E", "remove")
        self.rev = 2
        self.assert_hidden("E", decision)
        self.assert_hidden("E", direct)
        self.assertEqual(self.cmd("D", "read", entry_id=item)["level"], 2)
        view = self.operator("overview")
        self.assertEqual(view["workspace_id"], old["workspace_id"])
        self.assertEqual(view["run_id"], self.run)
        self.assertGreater(view["policy_revision"], old["policy_revision"])
        self.assertTrue(view["allow_public"] and view["allow_status"] and view["admin_id"] and view["rooms"])
        self.change("D", "E", "add_child")
        self.assert_hidden("E", direct)
        self.assert_hidden("E", decision)

    def test_strict_peer_delegation_and_broadcast(self):
        peer = {"source_id": self.ids["B"], "target_id": self.ids["D"]}
        self.h.configure_graph(self.t["A"], "custom", [peer], 1, graph_id=self.gid, links=self.links)
        self.rev = 2
        self.start(peer_tasks=False, allow_public=True, admin_id=self.ids["F"])
        graph = self.h.graph.describe(self.t["B"])
        routes = {member["label"]: member for member in graph["peers"]}
        self.assertFalse(routes["D"]["can_delegate"])
        self.assertTrue(routes["C"]["can_delegate"])
        with self.assertRaises(PermissionError):
            self.h.graph.request(self.t["B"], [{"peer_id": self.ids[x], "instruction": "test"}
                                                 for x in "CD"], self.gid, 2, "mixed")
        self.assertIsNone(self.h.claim(self.t["C"]))
        with self.assertRaises(PermissionError):
            self.h.graph.send(self.t["B"], self.gid, 2, "all", "test", broadcast=True)
        self.h.graph.send(self.t["B"], self.gid, 2, "one", "test", peer_id=self.ids["D"])
        self.assertEqual(self.h.graph.read_messages(self.t["D"])["messages"][0]["text"], "test")
        self.change("D", "E", "remove")
        self.assertFalse(self.cmd("A", "overview")["peer_tasks"])
        self.assertEqual(self.h.graph.read_messages(self.t["D"])["messages"][0]["text"], "test")

    def test_operator_room_and_stale_console(self):
        self.start()
        with self.assertRaises(ValueError):
            self.operator("create-room", purpose="test", members=[self.ids["B"]])
        view = self.operator("create-room", purpose="test", members=[self.ids[k] for k in "CD"])
        room = view["rooms"][0]["room_id"]
        self.assertEqual(self.cmd("C", "overview")["rooms"][0]["state"], "approved")
        self.assertEqual(self.cmd("A", "overview")["rooms"], [])
        item = self.publish("C", "room", "exchange", target_id=room)
        self.assert_hidden("B", item)
        old = self.run
        self.start()
        with self.assertRaises(SessionConflict):
            self.h.board.operator(self.ids["A"], self.rev, "close", old)
        self.assert_hidden("D", item)
        self.assertEqual(self.cmd("A", "overview")["run_id"], self.run)

    def test_task_notifications_and_context_stay_reference_only_after_prune(self):
        self.start()
        task = self.delegate()
        self.h.claim(self.t["C"])
        self.h.result(self.t["C"], task, 1, "completed", "secret response", stage=1)
        self.h.task_status(self.t["B"], task, acknowledge=True)
        self.assertNotIn("secret", json.dumps(self.h.graph.describe(self.t["B"])))
        self.now += 86400
        self.h.prune_payloads()
        self.restart()
        self.assertEqual(self.h.task_status(self.t["B"], task)["result"]["output"], "secret response")
        reply = self.h.snapshot(self.t["B"])["events"][-1]
        self.assertEqual(set(reply["content"]), {"entry_id"})
        self.assert_hidden("A", reply["content"]["entry_id"])

    def test_reminder_and_cursor_are_local_to_authorized_reader(self):
        self.start(admin_id=self.ids["F"])
        room = self.request()
        admin = self.h.snapshot(self.t["F"])["board"]
        self.assertEqual(admin["review_queue"], [room])
        self.assertNotIn("接口确认", json.dumps(admin, ensure_ascii=False))
        self.cmd("F", "review-room", room_id=room, action="approve")
        self.assertNotIn("admin_instructions", self.cmd("C", "overview"))
        self.assertEqual(self.h.snapshot(self.t["E"])["board"]["active_rooms"], [room])
        for _ in range(51):
            self.publish("C", "room", target_id=room)
        self.publish("B", "private")
        view = self.h.snapshot(self.t["D"])["board"]
        self.assertEqual(view["unread"], 51)
        self.assertEqual(len(view["unread_refs"]), 8)
        self.assertNotIn("hidden-title", json.dumps(view))
        self.assertEqual(self.cmd("F", "overview")["unread"], 0)
        page = self.cmd("D", "search", unread_only=True)
        self.assertEqual(len(page["items"]), 50)
        self.assertTrue(page["has_more"])
        self.assertNotIn("seq", page["items"][0])
        pointer = page["next_after"]
        with self.assertRaises(ValueError):
            self.cmd("E", "search", after=pointer)
        self.restart()
        item, = self.cmd("D", "search", after=pointer, unread_only=True)["items"]
        self.cmd("D", "read", entry_id=item["entry_id"])
        self.assertEqual(self.search("D", after=pointer, unread_only=True), [])
        self.assertEqual(self.cmd("D", "overview")["unread"], 50)
        self.cmd("F", "review-room", room_id=room, action="revoke")
        self.assertEqual(self.search("D", after=pointer), [])
        self.assertEqual(self.cmd("D", "overview")["unread_refs"], [])
        self.assertEqual(self.cmd("D", "overview")["active_rooms"], [])

    def test_expired_request_not_reviewable_and_no_implicit_grants(self):
        self.start(admin_id=self.ids["F"])
        room = self.request()
        self.now += 3600
        with self.assertRaises(SessionConflict):
            self.cmd("F", "review-room", room_id=room, action="approve")
        self.assertEqual(self.cmd("F", "overview")["pending_rooms"], 0)
        with self.assertRaises(PermissionError):
            self.publish("C", "room", target_id=room)
        with self.assertRaises(PermissionError):
            self.publish("F", "proposal", "knowledge")
        for duration in (0, False, 86401, 0.5):
            with self.assertRaises(ValueError):
                self.operator("create-room", members=[self.ids["B"], self.ids["C"]], purpose="ok", ttl_seconds=duration)
        self.assertFalse(self.operator("overview")["rooms"])

    def test_buffered_reply_is_private_until_fifo_releases_it(self):
        self.h._inbox_capacity = 1
        self.h.configure_runtime(self.t["D"], "codex", "", False)
        self.start()
        first, second = self.delegate("A", "B"), self.delegate("A", "D")
        self.h.claim(self.t["B"])
        self.h.claim(self.t["D"])
        self.h.result(self.t["B"], first, 1, "completed", "first", stage=1)
        receipt = self.h.result(self.t["D"], second, 1, "completed", "buffered-private", stage=1)
        self.assertEqual(receipt["status"], "buffered")
        self.assertTrue(receipt["auto_retry"])
        self.assertEqual(self.search("A", query="buffered-private"), [])
        with self.store.connect() as db:
            self.assertIsNone(db.execute("SELECT content FROM agent_reply_fifo").fetchone()[0])
            self.assertEqual(db.execute("SELECT body FROM board_pending_replies").fetchone()[0], "buffered-private")
        self.h = SessionExchange(self.store.connect, stage_timeout=60, clock=lambda: self.now, inbox_capacity=1)
        self.h.recover_unfinished()
        self.assertEqual(self.h.task_status(self.t["A"], second)["status"], "buffered")
        self.h.task_status(self.t["A"], first, acknowledge=True)
        self.assertEqual(self.h.task_status(self.t["A"], second)["result"]["output"], "buffered-private")
        self.assertEqual(len(self.search("A", query="buffered-private")), 1)
        self.assertEqual(self.search("B", query="buffered-private"), [])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM board_pending_replies").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM agent_reply_fifo").fetchone()[0], 0)

    def test_inbox_notices_are_rechecked_before_delivery(self):
        self.start(admin_id=self.ids["F"], allow_public=True)

        def notices(actor):
            return [(e["event"], e["content"]) for e in self.h.snapshot(self.t[actor])["events"]
                    if e["event"].startswith("board_")]

        room = self.request(targets="D")
        self.assertEqual(notices("F"), [("board_review_needed", {"run_id": self.run, "room_id": room})])
        self.assertEqual(notices("D"), [])
        self.cmd("F", "review-room", room_id=room, action="approve")
        self.assertEqual(notices("F"), [])
        self.assertEqual(notices("D"), [("board_room_open", {"run_id": self.run, "room_id": room})])
        entry = self.publish("C", "room", target_id=room)
        self.cmd("C", "revise", entry_id=entry, expected_version=1, title="new", body="secret")
        self.restart()
        self.assertEqual(notices("D")[1:], [("board_updated", {"run_id": self.run,
                                                              "entry_id": entry, "version": 2})])
        self.assertEqual(notices("A"), [])
        self.assertEqual(notices("F"), [])
        self.cmd("F", "review-room", room_id=room, action="revoke")
        self.assertEqual(notices("D"), [("board_access_changed", {"run_id": self.run})])
        draft = self.publish("C", "proposal")
        self.operator("proposal", entry_id=draft, action="approve", title="reviewed", body="ok")
        [(kind, ref)] = notices("A")
        self.assertEqual(kind, "board_updated")
        self.assertNotIn(draft, json.dumps(ref))
        self.assertEqual(set(ref), {"run_id", "entry_id", "version"})
        self.cmd("A", "read", entry_id=ref["entry_id"])
        self.assertEqual(notices("A"), [])
        self.operator("withdraw", entry_id=ref["entry_id"])
        self.assertEqual(notices("B"), [])
        self.start()
        self.assertEqual(notices("C"), [])
        self.assertEqual(notices("D"), [])

    def test_stale_reminders_cannot_block_following_delivery(self):
        self.start()
        room = self.operator("create-room", purpose="design", ttl_seconds=1,
                             members=[self.ids[k] for k in "CD"])["rooms"][0]["room_id"]
        for _ in range(101):
            self.publish("C", "room", "exchange", target_id=room)
        self.now += 2
        task = self.delegate("A", "D")
        first_page = self.h.snapshot(self.t["D"])
        self.assertEqual(first_page["events"], [])
        self.assertGreater(first_page["next_cursor"], 0)
        next_page = self.h.snapshot(self.t["D"], first_page["next_cursor"])
        self.assertEqual(next_page["events"][0]["task_id"], task)
        self.assertNotIn(room, json.dumps(next_page))
        self.assertNotIn("secret instruction", json.dumps(next_page))

    def test_reviewed_edge_and_execution_policy(self):
        self.start(admin_id=self.ids["F"])
        self.change("C", "D", "add_peer")
        self.restart()
        def dispatch(read):
            return self.h.graph.request(self.t["C"], [{"peer_id": self.ids["D"], "instruction": "inspect",
                "workspace_access": "read" if read else "write"}], self.gid, 2, "work")
        with self.assertRaises(PermissionError):
            dispatch(True)
        self.change("C", "D", "read")
        with self.assertRaises(PermissionError):
            dispatch(False)
        dispatch(True)
        task = self.h.claim(self.t["D"])
        self.assertFalse(task["execution_policy"]["write"])
        self.h.result(self.t["D"], task["task_id"], 1, "completed", "done", stage=1)
        with self.assertRaises(PermissionError):
            self.h.graph.request(self.t["D"], [{"peer_id": self.ids["C"], "instruction": "reverse"}],
                                 self.gid, 2, "reverse")

    def exchange_actions(self, actor, entry):
        with self.h._connect() as db:
            return [r[0] for r in db.execute("""SELECT action FROM board_audit
                WHERE run_id=? AND actor=? AND object_id=? AND action LIKE 'exchange.%' ORDER BY seq""",
                (self.run, self.ids[actor], entry))]

    def test_no_reply_room_read_is_one_private_atomic_exchange(self):
        self.start(admin_id=self.ids["F"])
        room = self.request(targets="D")
        self.cmd("F", "review-room", room_id=room, action="approve")
        q = self.publish("C", "room", "exchange", target_id=room, requires_reply=True,
                         wake_targets=[self.ids["D"]])
        self.cmd("D", "exchange", entry_id=q, action="begin")
        a = self.publish("D", "room", "exchange", target_id=room, conversation_id=q,
                         wake="request", wake_targets=[self.ids["C"]], requires_reply=False)
        self.cmd("D", "exchange", entry_id=q, action="finish")
        self.assertEqual(self.exchange_actions("D", q), ["exchange.begin", "exchange.finish"])
        self.restart()
        notice = self.h.claim(self.t["C"], expected=self.pending("C"))
        self.assertFalse(notice["notifications"][0]["requires_reply"])
        self.assert_hidden("F", a)
        self.assertEqual(self.exchange_actions("F", a), [])
        self.assertTrue(self.search("C", scope="room"))
        self.assertEqual(self.exchange_actions("C", a), [])
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: self.cmd("C", "read", entry_id=a), range(2)))
        self.assertEqual(self.exchange_actions("C", a),
                         ["exchange.begin", "exchange.read_only", "exchange.finish"])
        self.assertNotIn("exchange", self.cmd("C", "overview"))
        self.assertIsNone(self.pending("C"))
        self.cmd("F", "review-room", room_id=room, action="revoke")
        self.assert_hidden("C", a)
        self.assertEqual(len(self.exchange_actions("C", a)), 3)

    def test_read_only_audit_respects_explicit_exchange_and_reply_intent(self):
        self.start()
        for mode in ("silent", "explicit", "question"):
            entry = self.publish("B", "direct", "exchange", target_id=self.ids["A"],
                                 requires_reply=mode == "question")
            self.cmd("B", "read", entry_id=entry)
            self.assertEqual(self.exchange_actions("B", entry), [])
            if mode == "explicit":
                self.cmd("A", "exchange", action="begin", entry_id=entry)
            self.cmd("A", "read", entry_id=entry)
            if mode == "explicit":
                self.assertEqual(self.exchange_actions("A", entry), ["exchange.begin"])
                self.cmd("A", "exchange", action="finish", entry_id=entry)
                self.assertEqual(self.exchange_actions("A", entry), ["exchange.begin", "exchange.finish"])
            elif mode == "silent":
                self.assertEqual(self.exchange_actions("A", entry),
                                 ["exchange.begin", "exchange.read_only", "exchange.finish"])
            else:
                self.assertEqual(self.exchange_actions("A", entry), [])

    def test_restricted_exchange(self):
        self.start()
        entry = self.publish("B", "direct", "exchange", target_id=self.ids["A"])
        turn = self.cmd("A", "exchange", action="begin", entry_id=entry)
        self.assertEqual(turn["reply_target"], self.ids["B"])
        self.restart()
        with self.assertRaises(PermissionError):
            self.delegate("A", "D")
        with self.assertRaises(PermissionError):
            self.publish("A", "direct", "exchange", target_id=self.ids["D"])
        self.publish("A", "direct", "exchange", target_id=self.ids["B"])
        self.cmd("A", "exchange", action="finish", entry_id=entry)
        self.delegate("A", "D")

    def test_separate_reviewer_and_stale_request(self):
        self.start(admin_id=self.ids["F"])
        def request(key):
            return self.cmd("C", "request-change", kind="add_peer", request_id=key,
                            target_id=self.ids["F"], purpose="test")["change_id"]
        key = request("x")
        self.assertEqual(request("x"), key)
        with self.assertRaises(PermissionError):
            self.cmd("F", "review-change", change_id=key, action="approve")
        self.change("A", "B", "read")
        self.assertEqual(self.operator("dashboard")["changes"][0]["change_id"], key)
        self.now += 3601
        with self.assertRaises(SessionConflict):
            self.operator("change", change_id=key, action="approve")
        key = request("y")
        self.operator("change", change_id=key, action="approve")
        self.rev = 2
        self.assertEqual(self.operator("dashboard")["changes"], [])

    def test_council_is_not_retroactive(self):
        self.start(admin_id=self.ids["F"], council_root=self.ids["A"], council=[self.ids["A"]])
        first = self.publish("A", "council", "decision")
        self.change("C", "C", "join_council")
        self.assert_hidden("C", first)
        second = self.publish("A", "council", "decision")
        self.assertEqual(self.cmd("C", "read", entry_id=second)["level"], 3)
        self.operator("remove-council", target=self.ids["C"],
                      policy_revision=self.operator("overview")["policy_revision"])
        self.assert_hidden("C", second)
        self.assertFalse(self.cmd("C", "overview")["can_decide"])

    def test_downgrade_cancels_queued_writes(self):
        revision = self.start()["policy_revision"]
        task = self.delegate()
        def update():
            self.operator("access", source=self.ids["B"], target=self.ids["C"],
                          access="read", policy_revision=revision)
        update()
        with self.assertRaises(SessionConflict):
            update()
        self.assertEqual(self.h.task_status(self.t["B"], task)["status"], "cancelled")
        self.assertIsNone(self.h.claim(self.t["C"]))

    def pending(self, actor):
        with self.h._transaction() as (db, _):
            return self.h._pending_stage(db,self.ids[actor])

    def test_directional_wake_merge_and_revocation(self):
        self.start(admin_id=self.ids["F"])
        self.publish("A","direct","exchange",target_id=self.ids["B"])
        self.assertIsNone(self.pending("B"))
        one = self.publish("A","direct","exchange",target_id=self.ids["B"],requires_reply=True)
        two = self.publish("A","direct","exchange",target_id=self.ids["B"],wake="urgent")
        key = self.pending("B")
        self.restart()
        self.assertEqual(key,self.pending("B"))
        turn = self.h.claim(self.t["B"],expected=key,include_skill=True)
        self.assertEqual(turn["kind"],"board_wake")
        self.assertEqual([n["ref"] for n in turn["notifications"]],[two,one])
        self.assertNotIn("hidden-body",str(turn["notifications"]))
        self.assertIsNone(self.h.claim(self.t["B"],expected=key))
        self.publish("A","direct","exchange",target_id=self.ids["B"],wake="request")
        key = self.pending("B")
        self.change("A","B","mute")
        self.assertIsNone(self.h.claim(self.t["B"],expected=key))
        self.delegate("A","B")
        self.assertIsNone(self.pending("B"))
        self.assertTrue(self.h.claim(self.t["B"]))

    def test_room_wake_only_for_selected_members(self):
        self.start(admin_id=self.ids["F"])
        room = self.request()
        notice = self.h.claim(self.t["F"],expected=self.pending("F"))
        self.assertEqual(notice["notifications"][0]["ref"],room)
        self.cmd("F","review-room",room_id=room,action="approve")
        self.publish("C","room","exchange",target_id=room,wake="request",wake_targets=[self.ids["D"]])
        key = self.pending("D")
        self.assertIsNotNone(key)
        self.assertIsNone(self.pending("E"))
        self.cmd("F","review-room",room_id=room,action="revoke")
        self.assertIsNone(self.h.claim(self.t["D"],expected=key))

    def test_exchange_wait_does_not_consume_queue(self):
        self.start()
        entry = self.publish("A","direct","exchange",target_id=self.ids["B"])
        self.cmd("B","exchange",action="begin",entry_id=entry)
        task = self.delegate("A","B")
        self.assertEqual(self.h.task_status(self.t["A"],task)["wait_reason"],"waiting_exchange")
        self.now += 300
        self.assertEqual(self.h.claim(self.t["B"])["task_id"],task)

    def test_unrelated_and_conflicting_requests(self):
        self.start(admin_id=self.ids["F"])
        def submit(src,dst,kind):
            return self.cmd(src,"request-change",target_id=self.ids[dst],purpose="review",
                            request_id=src+dst+kind,kind=kind)["change_id"]
        unrelated = submit("B","C","read")
        conflict = submit("D","E","exchange")
        self.change("D","E","read")
        with self.assertRaises(SessionConflict):
            self.cmd("F","review-change",change_id=conflict,action="approve")
        self.cmd("F","review-change",change_id=unrelated,action="approve")

    def test_dispatch_policies(self):
        self.start()
        self.h.node_control(self.t["D"],"suspend","manual")
        def send(policy):
            return self.h.graph.request(self.t["A"],[{"peer_id":self.ids[n],"instruction":"work"} for n in "BD"],
                                        self.gid,1,policy,dispatch_policy=policy)
        with self.assertRaises(SessionConflict):
            send("atomic")
        receipt = send("best_effort")
        self.assertEqual(receipt["status"],"partial")
        self.assertEqual(receipt,send("best_effort"))
        self.assertEqual(receipt["rejected"][0]["peer_id"],self.ids["D"])
        jobs = send("wait_available")["tasks"]
        self.assertEqual(jobs[1]["status"],"suspended")
        self.h.node_control(self.t["D"],"resume")
        self.assertEqual(self.h.claim(self.t["D"])["task_id"],jobs[1]["task_id"])

    def test_strict_fifo_hard_timeout_recovery(self):
        from experiments.communication_lab.common import Lab, stage
        for policy in ("inherit_on_takeover","private","share_upstream"):
            with self.subTest(policy=policy), Lab("hybrid",["XC","CA","CB"],lambda *args,**kw: None,
                    peer_edges=[],clock=lambda:self.now,stage_timeout=10,inbox_capacity=1) as lab:
                h = lab.host
                h.board.operator(lab.ids["X"],1,"open")
                h.configure_runtime(lab.t["B"],"codex","",False)
                outer = lab.dispatch("X",{"C":"summarize"})["C"]
                c = lab.claim("C",outer)
                jobs = h.graph.request(lab.t["C"],[{"peer_id":lab.ids[k],"instruction":"test",
                    "delivery_policy":policy} for k in "AB"],lab.group["graph_id"],1,"jobs",stage(c))["tasks"]
                a,b = [lab.claim(k,j["task_id"]) for k,j in zip("AB",jobs)]
                lab.finish("A",a,"alpha")
                self.assertEqual("shared_results" in h.task_status(lab.t["X"],outer),policy=="share_upstream")
                self.assertTrue(h.result(lab.t["B"],**stage(b),status="completed",content="beta")["auto_retry"])
                h = SessionExchange(lab.store.connect,clock=lambda:self.now,stage_timeout=10,inbox_capacity=1)
                h.recover_unfinished()
                self.now = c["hard_deadline_at"]
                saved = h.task_control(lab.t["X"],outer,"inspect")
                self.assertEqual([x["content"]["output"] for x in saved["subtask_results"]],
                                 [] if policy=="private" else ["alpha","beta"])

    def test_native_result_and_approval_notifications(self):
        self.start(admin_id=self.ids["F"])
        task = self.delegate()
        self.h.claim(self.t["C"])
        self.h.result(self.t["C"],task,1,"completed","secret",stage=1)
        key = self.pending("B")
        self.assertIsNotNone(key)
        self.h.task_status(self.t["B"],task,acknowledge=True)
        self.assertIsNone(self.h.claim(self.t["B"],expected=key))
        self.change("A","D","read")
        key = self.pending("A")
        notice = self.h.claim(self.t["A"],expected=key)
        self.assertEqual(notice["notifications"][0]["state"],"approved")

    def test_tree_partial_dispatch_and_private_takeover(self):
        from experiments.communication_lab.common import Lab, stage
        with Lab("tree",["XC","CA","CB"],lambda *args,**kw: None,clock=lambda:self.now) as lab:
            h = lab.host
            task = lab.dispatch("X",{"C":"collect"})["C"]
            c = lab.claim("C",task)
            h.node_control(lab.t["B"],"suspend","manual")
            result = h.delegate_many(lab.t["C"],[{"child_id":lab.ids[k],"instruction":"work",
                "delivery_policy":"private"} for k in "AB"],upstream=stage(c),dispatch_policy="best_effort")
            self.assertEqual(result["status"],"partial")
            lab.finish("A",lab.claim("A",result["tasks"][0]["task_id"]),"only-for-C")
            h.task_control(lab.t["X"],task,"suspend","manual")
            view = h.task_control(lab.t["X"],task,"takeover")
            self.assertTrue(view["can_finish"])
            self.assertNotIn("only-for-C",str(view))
