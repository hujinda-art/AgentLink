"""Offline paired estimates for the Strict knowledge-reuse experiment."""
import argparse
import csv
import json
from pathlib import Path
from statistics import median
from .common import check
from .scale import ARMS, summary


def compare(rows, arms=ARMS, approval_ms=0):
    """Include one extra wait per L2 room, never per read or per round."""
    adjusted = []
    for row in rows:
        penalty = approval_ms * row["approvals"]
        adjusted.append(dict(row, ms=row["ms"] + penalty))
    grouped = list(summary(adjusted, arms))
    batches = {}
    for group in grouped:
        for arm in arms[1:]:
            key = group["stable"], group["n"], arm
            direct = group["arms"]["direct"]["ms"]
            data = dict(group["arms"][arm], direct_ms=direct, rounds=group["rounds"],
                        reps=group["reps"], stable=key[0], n=key[1], arm=arm,
                        approval_ms=approval_ms if arm.startswith("room") else 0)
            batches.setdefault(key, []).append(data)
    return batches


def crossing(batch, minimum=0.10, fraction=2/3, min_tail=2):
    """First sampled round meeting the paired rule through the entire remaining horizon."""
    if not batch:
        return None
    check([r["rounds"] for r in batch] == list(range(1, len(batch)+1)), "missing rounds")
    check(len({r["reps"] for r in batch}) == 1, "replicate count changed")
    tail = 0
    for row in reversed(batch):
        if row["wins"] < fraction * row["reps"] or row["saving"] < minimum:
            break
        tail += 1
    return len(batch) - tail + 1 if tail >= min_tail else None


def live_pairs(events):
    """Time from the first dispatch until the last return in a two-reader batch."""
    groups = {}
    for r in events:
        if r["event"] in ("dispatched", "completed"):
            pair = groups.setdefault(r["case"], {}).setdefault(r["task"], {})
            check(r["event"] not in pair, "duplicate event")
            pair[r["event"]] = r
    for name, group in sorted(groups.items()):
        check(len(group) == 2 and all(len(t) == 2 for t in group.values()), "incomplete pair")
        yield dict(batch=name,
                   seconds=round(max(t["completed"]["time"] for t in group.values()) -
                                 min(t["dispatched"]["time"] for t in group.values()), 3),
                   chars=sum(len(t["dispatched"]["body"]["instruction"]) for t in group.values()))


def load(path):
    return [json.loads(s) for s in path.read_text(encoding="utf8").splitlines()]


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--dir", type=Path, default=Path(__file__).resolve().parents[1] / "results")
    p.add_argument("--approval-ms", type=float, default=5165)
    args = p.parse_args()
    rows = load(args.dir / "q76scale.jsonl")
    groups = compare(rows)
    flat = []
    for key, batch in groups.items():
        last = batch[-1]
        print(*key, "crossing", crossing(batch), "round8",
              round(last["saving"]*100, 1), "wins", last["wins"])
        flat.extend(batch)
    long_path = args.dir / "q76long.jsonl"
    if long_path.exists():
        extended = load(long_path)
        for wait in sorted({0, args.approval_ms, 1000, 10000}):
            for key, batch in compare(extended, ("direct", "room"), wait).items():
                print(*key, "delay", wait, "break-even", crossing(batch, minimum=0),
                      "10% threshold", crossing(batch))
                flat.extend(batch)
    with (args.dir / "q76-paired.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(flat[0]))
        w.writeheader()
        w.writerows(flat)
    live = args.dir / "q76-live.jsonl"
    if live.exists():
        pairs = list(live_pairs(load(live)))
        for arm in "AB":
            batch = [r for r in pairs if r["batch"].startswith(arm)]
            print(arm, batch, "median", median(r["seconds"] for r in batch))


if __name__ == "__main__":
    main()
