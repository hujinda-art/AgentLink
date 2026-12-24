"""Use separate real host processes, synthetic session identities and disposable databases."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from agent_harness.instances import inspect_service, main, manage
from agent_harness.panel_switch import inventory, reserve
from agent_harness.profiles import Profile, ROOT, profiles
from agent_sessions.client import SessionClient, SessionRequestError


def unused_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        return sock.getsockname()[1]


def worker(profile):
    code = """from pathlib import Path
import sys
from agent_harness.server import serve_profile
from agent_harness.profiles import Profile
name,port,home,db=sys.argv[1:]
serve_profile('127.0.0.1',Profile(name,int(port),Path(home),Path(db)))
"""
    return subprocess.Popen([sys.executable,"-c",code,profile.name,str(profile.port),
                             str(profile.home),str(profile.database)],
                            env=dict(os.environ,AGENT_MODEL_BACKEND="demo",PYTHONUTF8="1"),
                            cwd=ROOT,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)


class HostProcesses(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def start_host(self,name):
        home = self.tmp/name
        p = Profile(name,unused_port(),home,home/"data/harness.db")
        proc = worker(p)
        def cleanup():
            if proc.poll() is None:
                try:
                    manage(p,"stop")
                    proc.wait(6)
                finally:
                    if proc.poll() is None:
                        proc.terminate()
            proc.communicate(timeout=8)
        self.addCleanup(cleanup)
        for _ in range(100):
            if proc.poll() is not None:
                self.fail(proc.communicate()[1].decode("utf8"))
            try:
                if inspect_service(p):
                    return p, proc
            except FileNotFoundError:
                pass
            time.sleep(.1)
        self.fail("host startup timeout")

    def test_tree_and_graph_at_once(self):
        first, process = self.start_host("dev")
        second, other = self.start_host("dev2")
        self.assertNotEqual(inspect_service(first)["pid"],inspect_service(second)["pid"])
        gate = Barrier(2,timeout=10)
        def exchange(p):
            api = SessionClient(p.port)
            a,b = [api.request("",dict(label=label)) for label in ("A","B")]
            parent,child = [SessionClient(p.port,m["token"]) for m in (a,b)]
            if p==first:
                parent.request("/tree/create",dict(member_tokens=[b["token"]]))
                parent.request("/delegate",dict(request_id="same",child_id=b["session_id"],instruction=p.name))
            else:
                graph = parent.request("/graph/create",dict(member_tokens=[b["token"]],manager_id=a["session_id"]))
                parent.request("/graph/request",dict(graph_id=graph["graph_id"],revision=graph["revision"],
                    request_id="same",tasks=[dict(peer_id=b["session_id"],instruction=p.name)]))
            task = child.request("/claim",{})["task"]
            self.assertEqual(task["instruction"],p.name)
            gate.wait()  # Both tasks must be running before either can return.
            child.request("/result",dict(task_id=task["task_id"],attempt=1,stage=1,status="completed",content="done-"+p.name))
            reply = parent.request("/task-status",dict(task_id=task["task_id"],acknowledge=True))
            self.assertEqual(reply["result"]["output"],"done-"+p.name)
            return a["token"],parent
        with ThreadPoolExecutor(max_workers=2) as pool:
            (token,_),(_,client) = pool.map(exchange,[first,second])
        with self.assertRaises(SessionRequestError) as denied:
            SessionClient(second.port,token).request("/tree")
        self.assertEqual(denied.exception.status,403)
        self.assertNotEqual(first.database.with_suffix(".board.key").read_bytes(),
                            second.database.with_suffix(".board.key").read_bytes())
        duplicate = worker(Profile("dev3",unused_port(),self.tmp/"dev3",first.database))
        error = duplicate.communicate(timeout=10)[1].decode("utf8")
        self.assertNotEqual(duplicate.returncode,0)
        self.assertIn("已有进程占用",error)
        manage(first,"stop")
        process.wait(8)
        self.assertIsNone(other.poll())
        self.assertTrue(client.request("/graph"))
        again,_ = self.start_host("dev")
        self.assertTrue(SessionClient(again.port,token).request("/tree"))

    def test_one_tab_after_starting_both(self):
        items = profiles(self.tmp, self.tmp/"release")
        with patch("agent_harness.instances.profiles", return_value=items), \
             patch("agent_harness.instances.manage", return_value={"pid": 42}) as start, \
             patch("agent_harness.instances.has_switch", side_effect=[False, True]), \
             patch("agent_harness.instances.webbrowser.open_new_tab") as open_tab, \
             patch.object(sys, "argv", ["instances", "start", "dev", "release", "--open"]):
            self.assertEqual(main(), 0)
            self.assertEqual(start.call_count, 2)
            open_tab.assert_called_once_with(items["release"].url + "/tree-panel")

    def test_switch_inventory(self):
        (self.tmp/"tree_instances.json").write_text('{"dev2":8766,"release2":18766}')
        items = profiles(self.tmp, self.tmp/"release")
        def inspect(p, *, timeout):
            if p.name == "release":
                raise RuntimeError("incorrect instance")
            if p.name == "dev2":
                return {"instance": "private", "pid": 123}
            return None
        with patch("agent_harness.panel_switch.profiles", return_value=items), \
             patch("agent_harness.panel_switch.inspect_service", side_effect=inspect):
            data = inventory(items["dev"].port)
        self.assertEqual(data["current"], "dev")
        self.assertEqual({row["name"]: row["status"] for row in data["instances"]},
                         dict(dev="current", dev2="online", release="unverified", release2="offline"))
        for row in data["instances"]:
            self.assertEqual(set(row), {"name", "port", "release", "status"})

    def test_linked_release_inventory(self):
        release = self.tmp / "release"
        path = release / "data/release-instances.json"
        path.parent.mkdir(parents=True)
        (self.tmp / "tree_instances.json").write_text('{"release2":18766}')
        path.write_text('{"release2":21000,"release5":21001}')
        hosts = profiles(self.tmp, release)
        self.assertEqual(hosts["release2"].port, 21000)
        self.assertEqual(hosts["release5"].home, release / "data/instances/release5")
        with self.assertRaises(ValueError):
            reserve("release5", root=self.tmp, release_root=release)
        path.write_text('{"dev3":21003}')
        with self.assertRaises(ValueError):
            profiles(self.tmp, release)

    def test_registry(self):
        manifest=self.tmp/"tree_instances.json"
        for invalid in ({"dev2":8000},{"other":8080},{"dev2":18765},{"release2":0},{"dev":9000}):
            manifest.write_text(json.dumps(invalid))
            with self.assertRaises(ValueError):
                profiles(self.tmp,self.tmp/"dist")
        manifest.write_text('{"dev2":8766,"release2":18766}')
        services=profiles(self.tmp,self.tmp/"dist")
        for kind in ("dsh","opencode"):
            self.assertEqual(len({p.adapter(kind)["stateDirectory"] for p in services.values()}),4)
        self.assertTrue(services["release2"].release)

    def test_web_registration_and_live_router_discovery(self):
        from desktop_router import with_panel_services
        release = self.tmp / "dist"
        fixed = profiles(self.tmp, release)
        config = {k: dict(port=p.port, database=str(p.database), state_root=str(p.home/"data"))
                  for k, p in fixed.items()}
        self.assertEqual(with_panel_services(config), config)
        for name in ("dev", "release", "dev../oops", "DevA", "dev" + "a"*25, 42):
            with self.assertRaises(ValueError):
                reserve(name, root=self.tmp, release_root=release)
        for name in ("dev3", "release-experiment"):
            item = reserve(name, root=self.tmp, release_root=release)
            self.assertEqual(item, profiles(self.tmp, release)[name])
            route = with_panel_services(config)[name]
            self.assertEqual(route["port"], item.port)
            self.assertEqual(Path(route["database"]), item.database)
            with self.assertRaises(ValueError):
                reserve(name, root=self.tmp, release_root=release)
        self.assertEqual(profiles(self.tmp, release, include_panel=False), fixed)
        self.assertFalse((self.tmp/"tree_instances.json").exists())
        self.assertEqual(len(profiles(self.tmp, release)), 4)
