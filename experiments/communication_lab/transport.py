"""Seven participants, six concurrent task channels and graph broadcasts."""
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from hashlib import sha256
from random import Random
from time import perf_counter

from .common import Lab, check

EDGES = ["AB", "AC", "BD", "BE", "CF", "CG"]
ERRORS = ("missing", "duplicate", "corrupted", "wrong_route", "order_errors")


def channel(lab, task, sender, recipient, prefix, size, seed):
    rng = Random(f"{seed}/{prefix}")
    expected = []
    last = 0
    for i in range(size):
        key = f"{prefix}-{i}"
        text = f"{key}|校验🧪{rng.getrandbits(128):032x}"
        expected.append(text)
        args = (lab.t[sender], task, "note", text, key)
        receipt = lab.host.send_task_message(*args)
        check(receipt["status"] == "queued", receipt)
        if not i:
            check(lab.host.send_task_message(*args) == receipt, "duplicate receipt")
        lab.log("queued", task=task, seq=receipt["seq"], key=key, sender=sender, receiver=recipient,
                digest=sha256(text.encode()).hexdigest())
    # An upstream cursor also includes its direct subtasks. Score each task once.
    messages = []
    while True:
        page = lab.host.read_task_updates(lab.t[recipient], task, last)
        messages.extend(r for r in page["updates"] if r["event"] == "task_message" and r["task_id"] == task)
        if not page["has_more"]:
            break
        last = page["next_after"]
    actual = [r["content"]["text"] for r in messages]
    for r in messages:
        lab.log("read", task=task, seq=r["seq"], receiver=recipient,
                digest=sha256(r["content"]["text"].encode()).hexdigest())
    ids = [x.split("|")[0] for x in actual]
    wanted = [x.split("|")[0] for x in expected]
    return Counter(sent=size, read=len(actual), retries=1,
                   missing=len(set(wanted)-set(ids)), duplicate=len(ids)-len(set(ids)),
                   corrupted=sum(x not in expected for x in actual),
                   wrong_route=sum(r["content"]["from_session_id"] != lab.ids[sender]
                                   or r["task_id"] != task for r in messages),
                   order_errors=int(actual != expected))


def run(log, seed, rounds=20, size=44):
    summary = {}
    for mode in ("tree", "graph"):
        start = perf_counter()
        totals = Counter()
        with Lab(mode, EDGES, log) as lab, ThreadPoolExecutor(max_workers=12) as pool:
            outsider = lab.host.register("outside")
            for i in range(rounds):
                jobs, work = {}, {}
                for p, targets in (("A", "BC"), ("B", "DE"), ("C", "FG")):
                    tasks = {c: f"round-{i}-{p}{c}" for c in targets}
                    jobs.update(lab.dispatch(p, tasks, work.get(p)))
                    for c in targets:
                        work[c] = lab.claim(c, jobs[c])
                        check(work[c]["instruction"] == tasks[c], "instruction mismatch")
                try:
                    lab.host.read_task_updates(outsider["token"], jobs["D"])
                except PermissionError:
                    totals["blocked"] += 1
                else:
                    raise AssertionError("outsider read task")
                try:
                    if mode == "tree":
                        lab.dispatch("A", {"D": "skip level"})
                    else:
                        lab.host.graph.send(lab.t["A"], lab.group["graph_id"], 1, f"deny-{i}",
                                            "outside", peer_id=outsider["session_id"])
                except PermissionError:
                    totals["blocked"] += 1
                else:
                    raise AssertionError("unexpected route accepted")
                batch = [pool.submit(channel, lab, jobs[c], a, b, f"{mode}-{i}-{a}{b}", size, seed)
                         for p, c in EDGES for a, b in [(p, c), (c, p)]]
                for future in batch:
                    totals.update(future.result())
                if mode == "graph":
                    source = "ABCDEFG"[i % 7]
                    key = f"broadcast-{i}"
                    group = lab.group
                    sent = lab.host.graph.send(lab.t[source], group["graph_id"], group["revision"],
                                               key, key, broadcast=True)
                    for n, token in lab.t.items():
                        mail = lab.host.graph.read_messages(token)
                        msgs = mail["messages"]
                        if n == source:
                            check(not msgs, "broadcast loopback")
                            continue
                        check(len(msgs) == 1 and msgs[0]["message_id"] == sent["message_id"]
                              and msgs[0]["text"] == key and msgs[0]["from_session_id"] == lab.ids[source],
                              "broadcast mismatch")
                        lab.host.graph.read_messages(token, mail["next_after"])
                        totals["broadcast_reads"] += 1
                for p, c in reversed(EDGES):
                    reply = f"result-{i}-{c}"
                    lab.finish(c, work[c], reply)
                    check(lab.receive(p, jobs[c]) == reply, "wrong result")
                    totals["results"] += 1
                log("round", mode=mode, index=i, counts=dict(totals))
            check(all(lab.host.claim(token) is None for token in lab.t.values()), "extra claim")
        summary[mode] = dict(totals, seconds=round(perf_counter()-start, 3))
    return summary
