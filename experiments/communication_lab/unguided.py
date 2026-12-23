"""Offline consistency checks for the Q75 prompt-blind group. No model or DB access."""
import argparse
import csv
import json
import re
from pathlib import Path

from .replay import records

HERE = Path(__file__).resolve().parent
CUES = re.compile(
    r"黑板|共享|匿名|申请|公告|订阅|拓扑|节点|权限|委派|上级|下级|工具|模型|发布|审批|临时区|房间|任务"
    r"|L[0-5]|board_|tree_|skill|mcp|agent|harness", re.I
)


def verify(path, index, cases):
    with index.open(encoding="utf-8-sig", newline="") as stream:
        events = list(csv.DictReader(stream))
    events_by_id = {e["条目ID"]: e for e in events}
    if len(events_by_id) != len(events):
        raise ValueError("重复事件")
    requests = {}
    for item in cases:
        key = item["case"] + str(item["recipient"])
        if key in requests or CUES.search(item["instruction"]):
            raise ValueError(f"题面含提示或编号重复 {key}")
        requests[key] = item
    rows = list(records(path))
    if len({r["run"] for r in rows}) != 1 or len({r["entry"] for r in rows}) != len(rows):
        raise ValueError("轮次不唯一或条目重复")
    direct = {e["条目ID"] for e in events if e["委派者"] == "0"}
    if direct != {r["entry"] for r in rows if r["task"]}:
        raise ValueError("根任务归档与索引不一致")
    if set(requests) != {r["case"] for r in rows if r["task"]}:
        raise ValueError("题集与实发题目不一致")
    times = {}
    for key, item in requests.items():
        task = sorted((r for r in rows if r["case"] == key and r["task"]), key=lambda r: r["time"])
        if len({r["task"] for r in task}) != 1:
            raise ValueError(f"任务不唯一 {key}")
        if [r["event"] for r in task if r["event"] != "update_checkpoint"] != ["dispatched", "completed"]:
            raise ValueError(f"存在额外消息或缺失交付 {key}")
        for r in task:
            e = events_by_id[r["entry"]]
            if (e["实验"], e["任务ID"], e["执行者"], e["事件"]) != (
                key, r["task"], str(item["recipient"]), r["event"]
            ):
                raise ValueError(f"事件不匹配 {key}")
        body = task[0]["body"]
        pattern = re.escape(item["instruction"]).replace(re.escape("{staff_4}"), "[0-9a-f]{32}")
        if body.get("context") or not re.fullmatch(pattern, body["instruction"]):
            raise ValueError(f"实发文本与预设不符 {key}")
        times[key] = round(task[-1]["time"] - task[0]["time"], 1)
    return times


def main():
    parser = argparse.ArgumentParser(description="只核验题面与记录完整性，行为和答案需另行判读。")
    parser.add_argument("--dir", type=Path, default=HERE.parent / "results")
    folder = parser.parse_args().dir
    cases = json.loads((HERE / "unguided_cases.json").read_text(encoding="utf-8"))
    print(json.dumps(verify(folder / "q75.jsonl", folder / "q75-index.csv", cases), indent=2))


if __name__ == "__main__":
    main()
