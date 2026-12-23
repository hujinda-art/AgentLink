"""Offline audit for DSH runs. Use --extract on the original DSH host."""

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

from .cases import LINKS, NODES, grade

ROOT = Path(__file__).parent
OUT = ROOT / "dsh"
COUNTS = OUT / "calls.json"


def load(path):
    return json.loads(path.read_text(encoding="utf8"))


def extract():
    from tree_node_dsh.conversation import find_conversation_log

    files = [
        find_conversation_log(p.read_text().strip())
        for p in Path("data/topo-dsh-pilot").glob("*.id")
    ]
    calls = json.loads(
        subprocess.check_output(["node", ROOT / "native_counts.cjs", *files])
    )
    keys = {
        x["task"]
        for p in OUT.glob("DSH-*.json")
        for x in load(p)["events"]
        if x["event"] == "dispatched"
    }
    COUNTS.write_text(
        json.dumps({k: calls[k] for k in sorted(keys) if k in calls}, indent=1),
        encoding="utf8",
    )


def answer(row):
    value = row.get("answer") or ""
    if row.get("status") != "completed":
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


def summarize(top, exp, counts):
    paths = [OUT / f"DSH-{top}-{exp}-{k}.json" for k in ([1, 2] if exp == 26 else [1])]
    if not all(p.exists() for p in paths):
        return
    rows = list(map(load, paths))
    if not all("status" in row for row in rows):
        return
    draft = answer(rows[0]) if exp == 26 else None
    final = answer(rows[-1])
    parts = grade(exp, final, draft)
    calls, tools = Counter(), Counter()
    elapsed = queued = 0
    routes = []
    errors = 0
    missing = []
    for row in rows:
        events = row["events"]
        end = next(
            e["t"]
            for e in events
            if e["task"] == row["task"] and e["event"] == row["status"]
        )
        elapsed += end
        queued += next(
            (
                e["t"]
                for e in events
                if e["task"] == row["task"] and e["event"] == "claimed"
            ),
            end,
        )
        dispatched = {e["task"]: e for e in events if e["event"] == "dispatched"}
        for task, event in dispatched.items():
            edge = event["parent"] + event["child"]
            if edge != "PA":
                assert (
                    edge in LINKS[top]
                    or (top == "graph" and edge[::-1] in LINKS[top])
                    or (top == "hybrid" and edge == "ED")
                )
                routes.append(edge)
            if task not in counts:
                missing.append(task)
                continue
            count = counts[task]
            calls[event["child"]] += count["steps"]
            tools.update(count["tools"])
            errors += count["errors"]
    values = [calls[n] for n in NODES]
    jain = sum(values) ** 2 / (5 * sum(v * v for v in values)) if any(values) else 0
    return {
        "top": top,
        "exp": exp,
        "points": parts,
        "score": sum(parts.values()),
        "submitted": isinstance(final, dict),
        "seconds": round(elapsed, 3),
        "queue": round(queued, 3),
        "steps": values,
        "jain": round(jain, 3),
        "routes": routes,
        "tools": tools,
        "errors": errors,
        "missing": missing,
    }


if __name__ == "__main__":
    if "--extract" in sys.argv:
        extract()
    counts = load(COUNTS)
    data = [
        s for exp in [24, 25, 26] for top in LINKS if (s := summarize(top, exp, counts))
    ]
    for s in data:
        print(
            s["exp"],
            s["top"],
            s["score"],
            s["seconds"],
            s["queue"],
            s["steps"],
            s["jain"],
            s["errors"],
            len(s["missing"]),
            ",".join(s["routes"]),
        )
    print(
        Counter(k for c in counts.values() for k in c["models"]),
        sum(c["turns"] - c["ends"] for c in counts.values()),
    )
    if len(data) == 15 and not any(s["missing"] for s in data):
        (OUT / "summary.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=1), encoding="utf8"
        )
