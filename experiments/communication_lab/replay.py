"""Search a local, participant-exported experiment transcript without reading a live database."""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path


def records(path, *, case="", task="", query="", event=""):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            item = json.loads(line)
            if case and case != item["case"]:
                continue
            if task and not item["task"].startswith(task):
                continue
            if event and item["event"] != event:
                continue
            if query.casefold() in json.dumps(item["body"], ensure_ascii=False).casefold():
                yield item


def main():
    if not sys.stdout.isatty() and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="查询已导出的本轮实验通信，默认显示摘要。")
    parser.add_argument("--file", type=Path, default=Path(__file__).resolve().parents[1] / "results/q74.jsonl")
    parser.add_argument("--case", default="", help="实验标签，如 known1")
    parser.add_argument("--task", default="", help="完整任务 ID 或其前缀")
    parser.add_argument("--event", default="", help="例如 dispatched、task_message 或 completed")
    parser.add_argument("--query", default="", help="正文关键词")
    parser.add_argument("--full", action="store_true", help="显示完整正文")
    args = parser.parse_args()
    for row in records(args.file, case=args.case, task=args.task, event=args.event, query=args.query):
        when = datetime.fromtimestamp(row["time"]).isoformat(timespec="seconds")
        print(when, row["case"], row["task"], row["event"], row["entry"], "v" + str(row["v"]))
        body = json.dumps(row["body"], ensure_ascii=False)
        print(body if args.full else body[:100])


if __name__ == "__main__":
    main()
