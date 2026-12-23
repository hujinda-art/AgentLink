"""Exhaustively exercise all 12 ordered pairs against a fixed permission matrix."""
from itertools import permutations

from .common import Lab, check


def run(log, rounds):
    results = {}
    for mode, allowed in {
        "tree": {"AB", "AC", "BD"},
        "graph": {"AB", "BA", "AC", "CA", "BD", "DB", "CD", "DC"},
        "hybrid": {"AB", "AC", "BD", "CD", "DC"},
    }.items():
        stats = results[mode] = dict(attempts=0, completed=0, denied=0)
        with Lab(mode, ["AB", "AC", "BD"], log, peer_edges=["CD"]) as lab:
            for i in range(rounds):
                for a, b in permutations("ABCD", 2):
                    marker = f"{mode}-{i}-{a}{b}"
                    stats["attempts"] += 1
                    try:
                        job = lab.dispatch(a, {b: marker})[b]
                    except PermissionError:
                        check(a+b not in allowed, marker)
                        log("denied", mode=mode, sender=a, receiver=b)
                        stats["denied"] += 1
                        continue
                    check(a+b in allowed, marker)
                    work = lab.claim(b, job)
                    check(work["instruction"] == marker, marker)
                    lab.finish(b, work, marker)
                    check(lab.receive(a, job) == marker, marker)
                    stats["completed"] += 1
    return results
