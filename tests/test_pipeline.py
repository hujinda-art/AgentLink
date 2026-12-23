import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError
from time import monotonic, sleep

from agent_sessions.pipeline import InferencePipeline, RequestWindow, Throttled


class PipelineTests(unittest.TestCase):
    def test_capacity_rejection_drains_then_retries_only_rejected_request(self):
        prepared, calls = Counter(), Counter()
        starts, ends = [], []
        gate = Barrier(3)
        lock = Lock()

        def prepare(n):
            prepared[n] += 1
            return n

        def worker(n, deadline):
            with lock:
                starts.append((n, monotonic()))
                calls[n] += 1
                early = n<3 and calls[n]==1
            if early:
                gate.wait(timeout=3)
            if n==1 and early:
                return Throttled.from_header("1")
            sleep(.025)
            ends.append((n, monotonic()))
            return n*10

        with ThreadPoolExecutor(max_workers=4) as executor:
            pipe = InferencePipeline(executor,3)
            jobs = ((i,lambda i=i:prepare(i)) for i in range(7))
            out = list(pipe.run(jobs,worker,deadline=monotonic()+8))
        self.assertEqual(len(out),7)
        self.assertEqual(dict(out),{i:i*10 for i in range(7)})
        self.assertEqual(prepared,Counter(range(7)))
        self.assertEqual(calls,Counter([*range(7),1]))
        self.assertEqual(pipe.peak,3)
        self.assertEqual(pipe.rejections,1)
        self.assertGreaterEqual(starts[3][1]-starts[2][1],.99)
        self.assertTrue(all(start>=end for (_,start),(_,end) in zip(starts[3:],ends[1:])))
        self.assertEqual([k for k,_ in starts[3:]],[1,3,4,5,6])

    def test_rejection_beyond_budget_preserves_successful_sibling(self):
        join = Barrier(2)
        def worker(n, deadline):
            join.wait(timeout=3)
            if n==0:
                return Throttled(100)
            sleep(.02)
            return n
        with ThreadPoolExecutor(2) as pool:
            pipe = InferencePipeline(pool,2)
            results = dict(pipe.run([(n,lambda n=n:n) for n in range(4)],worker,deadline=monotonic()+5))
        self.assertEqual(results[1],1)
        self.assertEqual(len(results),4)
        self.assertTrue(all(isinstance(results[x],Throttled) for x in (0,2,3)))

    def test_unknown_outcome_not_retried(self):
        calls = []
        def worker(key, deadline):
            calls.append(key)
            raise ConnectionResetError()
        with ThreadPoolExecutor(1) as pool:
            pipe = InferencePipeline(pool,1)
            with self.assertRaises(ConnectionResetError):
                list(pipe.run([("one",lambda:1)],worker,deadline=monotonic()+5))
        self.assertEqual(calls,[1])

    def test_never_sleep_past_budget(self):
        with ThreadPoolExecutor(1) as pool:
            pipe = InferencePipeline(pool,1)
            result = list(pipe.run([(3,lambda:None)],lambda *args: Throttled(60),deadline=monotonic()+2))
        self.assertEqual(result,[(3,Throttled(60))])
        self.assertEqual(pipe.rejections,1)


class ModelWindowTests(unittest.TestCase):
    def test_production_model_drains_on_429_and_recovers(self):
        import json
        from agent_harness.model import Model

        calls, events = Counter(), []
        barrier = Barrier(2)
        lock = Lock()
        def respond(req, timeout):
            key = json.loads(req.data)["messages"][1]["content"]
            with lock:
                calls[key] += 1
                events.append(("start",key,monotonic()))
            if key in ("A","B") and calls[key]==1:
                barrier.wait(timeout=3)
                if key=="A":
                    raise HTTPError(req.full_url,429,"throttle",{"Retry-After":"1"},BytesIO())
                sleep(.08)
            sleep(.02)
            events.append(("finish",key,monotonic()))
            return BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')

        with patch.dict("os.environ",dict(AGENT_MODEL_BACKEND="openai_compatible",MODEL_API_KEY="fixture",
                        MODEL_NAME="fixture",AGENT_MODEL_CONCURRENCY="2")), patch(
                        "agent_harness.model.urllib.request.urlopen",side_effect=respond):
            model = Model()
            with ThreadPoolExecutor(4) as pool:
                first = [pool.submit(model.answer,"test",k) for k in "AB"]
                follow = [pool.submit(model.answer,"test",k) for k in "CD"]
                self.assertEqual([f.result() for f in first+follow],["ok"]*4)
            self.assertEqual(calls,Counter("AABCD"))
            self.assertEqual([e[0] for e in events[3:]],["start","finish"]*3)
            self.assertGreaterEqual(events[3][2]-events[1][2],.99)
            self.assertEqual(model.window.active,0)
            self.assertGreater(model.window.serial_until,monotonic())

    def test_retry_after_outside_budget_is_not_ignored(self):
        window = RequestWindow(3)
        def fail(remaining):
            raise HTTPError("http://example.invalid",429,"busy",{"Retry-After":"30"},BytesIO())
        with self.assertRaises(HTTPError):
            window.call(fail,deadline=monotonic()+5)
        with self.assertRaises(TimeoutError):
            window.call(self.fail,deadline=monotonic()+1)
        self.assertFalse(window.queue)
        self.assertEqual(window.active,0)

    def test_non_capacity_error_not_resubmitted(self):
        window = RequestWindow(2)
        attempts = []
        def fail(remaining):
            attempts.append(remaining)
            raise HTTPError("http://example.invalid",403,"forbidden",{},BytesIO())
        with self.assertRaises(HTTPError):
            window.call(fail,deadline=monotonic()+1)
        self.assertEqual(len(attempts),1)
        self.assertEqual(window.serial_until,0)
