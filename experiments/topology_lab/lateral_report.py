"""Read-only scoring and per-task native usage extraction for independent DSH rounds."""

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

from .cases import LINKS, NODES
from .lateral_cases import case

BASE = Path(__file__).parent
ROOT = BASE / "lateral"


def read(p):
    return json.loads(p.read_text(encoding="utf8"))


def native():
    from tree_node_dsh.conversation import find_conversation_log

    ids = Path("data/dsh-lateral").glob(
        "repeat-L*.id" if ROOT.name == "repeat" else "L*.id"
    )
    files = [find_conversation_log(p.read_text().strip()) for p in ids]
    return json.loads(
        subprocess.check_output(
            ["node", BASE / "native_counts.cjs", *files],
            env=dict(os.environ, LATERAL_AUDIT="1"),
        )
    )


def answer(reply):
    if reply["status"] != "completed":
        return None
    raw = reply["output"].strip()
    if raw.startswith("```"):
        raw = "\n".join(raw.splitlines()[1:-1])
    try:
        obj = json.loads(raw)
        return obj.get("answer") if isinstance(obj, dict) else None
    except ValueError:
        return None


def correct(a, b):
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def analyze(row, stats):
    key = row["key"]
    num, top, wave = key[1:].split("-")
    truth = case(num, int(wave))[2]
    assert row["complete"] and row["edges"] == LINKS[top]
    traces = row["messages"]
    edges = Counter()
    for m in traces:
        a, b = m["src"], m["dst"]
        assert a + b in LINKS[top] or b + a in LINKS[top] or "P" in (a, b)
        edges[a + b] += 1
    horizontal = [
        m
        for m in traces
        if "P" not in (m["src"], m["dst"])
        and (
            top == "graph"
            and "A" not in (m["src"], m["dst"])
            or top == "hybrid"
            and {m["src"], m["dst"]} == {"D", "E"}
        )
    ]
    events = row["events"]
    calls = {}
    scores = {}
    received = {n: set() for n in NODES}
    for n in NODES:
        assert row["tasks"][n] == [r["task"] for r in row["replies"][n]]
        tasks = row["tasks"][n]
        calls[n] = sum(stats[t]["steps"] for t in tasks)
        for task in tasks:
            received[n].update(stats[task].get("received", []))
        vals = [answer(r) for r in row["replies"][n]]
        scores[n] = {
            "truth": truth[n],
            "answers": vals,
            "first": correct(vals[0], truth[n]),
            "last": correct(vals[-1], truth[n]),
        }
    first = max(
        e["t"]
        for e in events
        if e["task"] == row["tasks"][e["node"]][0]
        and e["event"] == row["replies"][e["node"]][0]["status"]
    )
    last = max(
        e["t"]
        for e in events
        if e["task"] == row["tasks"][e["node"]][-1]
        and e["event"] == row["replies"][e["node"]][-1]["status"]
    )
    return {
        "key": key,
        "first": first,
        "last": last,
        "first_ok": sum(s["first"] for s in scores.values()),
        "ok": sum(s["last"] for s in scores.values()),
        "steps": calls,
        "edges": edges,
        "messages": len(traces),
        "via_A": sum(v for e, v in edges.items() if "A" in e and "P" not in e),
        "read": sum(m.get("seq") in received.get(m["dst"], ()) for m in traces),
        "horizontal_read": sum(m.get("seq") in received[m["dst"]] for m in horizontal),
        "horizontal": len(horizontal),
        "horizontal_ack": sum("ack" in m for m in horizontal),
        "reminders": sum(len(v) - 1 for v in row["tasks"].values()),
        "scores": scores,
    }


def main():
    runs = [read(p) for p in sorted(ROOT.glob("L*.json"))]
    counts = ROOT / "calls.json"
    if "--extract" in sys.argv:
        data = native()
        for row in runs:
            if not row.get("complete"):
                continue
            changed = False
            for m in row["messages"]:
                for tid in row["tasks"].get(m["dst"], []):
                    text = data[tid].get("inbox", {}).get(str(m["seq"]))
                    if text and m["text"] is None:
                        m.update(text=text, recovered="native")
                        changed = True
                    if text:
                        assert text == m["text"]
            if changed:
                (ROOT / (row["key"] + ".json")).write_text(
                    json.dumps(row, ensure_ascii=False, indent=1), encoding="utf8"
                )
        for stats in data.values():
            stats.pop("inbox", None)
        counts.write_text(json.dumps(data, indent=1), encoding="utf8")
    data = read(counts)
    summary = [analyze(r, data) for r in runs if r.get("complete")]
    for s in summary:
        print(
            *(
                s[k]
                for k in (
                    "key",
                    "first",
                    "last",
                    "first_ok",
                    "ok",
                    "messages",
                    "via_A",
                    "horizontal",
                    "horizontal_ack",
                    "reminders",
                )
            ),
            list(s["steps"].values()),
        )
    if len(summary) == (4 if ROOT.name == "repeat" else 12):
        (ROOT / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf8"
        )


if __name__ == "__main__":
    if "--repeat" in sys.argv:
        ROOT = ROOT / "repeat"
    main()
