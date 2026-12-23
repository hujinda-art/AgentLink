"""Strict fan-out microbenchmark. Only synthetic data in temporary SQLite databases."""
import argparse
import json
import random
from pathlib import Path
from statistics import median
from time import perf_counter

from .common import Lab, check

ARMS = ("direct", "region", "room", "region-search", "room-search")
SIZES = (1, 2, 4, 8, 16)


def run_arm(n, rounds, arm, stable=False):
    """The administrator A is outside the B -> reader star. One writer, n readers."""
    if arm not in ARMS or not 1 <= n <= 24 or rounds < 1:
        raise ValueError((arm, n, rounds))
    readers = [chr(67 + i) for i in range(n)]
    edges = ["AB"] + ["B" + c for c in readers]
    with Lab("tree", edges, lambda *args: None) as lab:
        t, ids, host = lab.t, lab.ids, lab.host
        host.create_tree(t["A"], [t[x] for x in ["B", *readers]], "star")
        host.configure_tree(t["A"], "custom", [], [
            dict(parent_id=ids[p], child_id=ids[c]) for p, c in edges], 1)
        board = host.board
        run = board.operator(ids["A"], 2, "open", admin_id=ids["A"])["run_id"]
        members = [ids[x] for x in ["B", *readers]]
        scope = arm.split("-")[0]
        search_each = arm.endswith("-search")
        counters = dict(writes=0, reads=0, searches=0, approvals=0, setup_calls=0,
                        hits=0, correct=0, body_bytes=0)

        def call(who, op, **kw):
            return board.agent(t[who], op, dict(run_id=run, **kw))

        def post(target, body, key):
            counters["writes"] += 1
            counters["body_bytes"] += len(body.encode())
            return call("B", "publish", scope=scope, target_id=target, title="表",
                        section="exchange" if arm == "direct" else "knowledge",
                        request_id=key, body=body)["entry_id"]

        start = perf_counter()
        target = ref = None
        if scope == "region":
            target = board.operator(ids["A"], 2, "create-region", run, members=members,
                                    name="test", deciders=[], policy_revision=1)["regions"][0]["region_id"]
            counters["setup_calls"] = 1
        elif scope == "room":
            target = call("B", "request-room", request_id="join", members=members,
                          purpose="test", ttl_seconds=3600)["room_id"]
            call("A", "review-room", room_id=target, action="approve")
            counters.update(approvals=1, setup_calls=2)
        setup = perf_counter() - start
        cache, refs = {}, {}
        elapsed = setup
        results = []
        for i in range(1, rounds + 1):
            version = 1 if stable else i
            body = f"V{version:03d}|" + "栖霞港" * 56
            before = perf_counter()
            if i == 1 or not stable:
                if arm == "direct":
                    for c in readers:
                        refs[c] = post(ids[c], body, f"{i}-{c}")
                elif i == 1:
                    ref = post(target, body, "initial")
                else:
                    call("B", "revise", entry_id=ref, expected_version=i-1, title="表", body=body)
                    counters["writes"] += 1
                    counters["body_bytes"] += len(body.encode())
            for c in readers:
                if stable and c in cache:
                    counters["hits"] += 1
                else:
                    if arm != "direct" and (search_each or c not in refs):
                        items = call(c, "search", scope=scope, target_id=target, query="表")["items"]
                        check(len(items) == 1 and items[0]["entry_id"] == ref, "unexpected result")
                        refs[c] = items[0]["entry_id"]
                        counters["searches"] += 1
                    result = call(c, "read", entry_id=refs[c])
                    check(result["version"] == (1 if arm == "direct" else version), "stale")
                    cache[c] = result["body"]
                    counters["reads"] += 1
                check(cache[c] == body, "body mismatch")
                counters["correct"] += 1
            elapsed += perf_counter() - before
            results.append(dict(n=n, arm=arm, stable=stable, rounds=i, ms=elapsed*1000,
                                setup_ms=setup*1000, **counters))
        return results


def summary(rows, arms=ARMS):
    pairs = {}
    for row in rows:
        key = (row["stable"], row["n"], row["rounds"], row["rep"])
        pair = pairs.setdefault(key, {})
        check(row["arm"] not in pair, key)
        check(row["correct"] == row["n"] * row["rounds"], row)
        pair[row["arm"]] = row["ms"]
    groups = {}
    for key, pair in pairs.items():
        check(set(pair) == set(arms), key)
        groups.setdefault(key[:3], []).append(pair)
    for (stable, n, rounds), batch in sorted(groups.items()):
        yield dict(stable=stable, n=n, rounds=rounds, reps=len(batch),
                   arms={a: dict(ms=median(p[a] for p in batch),
                                 delta=median(p["direct"] - p[a] for p in batch),
                                 wins=sum(p[a] < p["direct"] for p in batch),
                                 saving=median(1 - p[a]/p["direct"] for p in batch)) for a in arms})


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--rounds", type=int, default=8)
    p.add_argument("--reps", type=int, default=7)
    p.add_argument("--sizes", nargs="+", type=int, default=SIZES)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--report", action="store_true")
    p.add_argument("--approval-sweep", action="store_true",
                   help="Only compare direct vs room with a revision every round.")
    args = p.parse_args()
    arms = ("direct", "room") if args.approval_sweep else ARMS
    if args.report:
        rows = [json.loads(line) for line in args.out.read_text(encoding="utf8").splitlines()]
        print(json.dumps(list(summary(rows, arms))))
        return
    if args.reps < 1 or args.rounds < 1 or len(set(args.sizes)) != len(args.sizes):
        p.error("invalid design")
    rng = random.Random(args.seed)
    args.out.parent.mkdir(exist_ok=True, parents=True)
    with args.out.open("x", encoding="utf8") as stream:
        for rep in range(args.reps):
            blocks = [(n, stable) for n in args.sizes
                      for stable in ((False,) if args.approval_sweep else (False, True))]
            rng.shuffle(blocks)
            for n, stable in blocks:
                for arm in rng.sample(arms, len(arms)):
                    for row in run_arm(n, args.rounds, arm, stable):
                        stream.write(json.dumps(dict(row, rep=rep, seed=args.seed)) + "\n")
                    stream.flush()
                print(rep, n, stable, flush=True)


if __name__ == "__main__":
    main()
