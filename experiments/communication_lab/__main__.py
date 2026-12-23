"""Run from repository root with python -m experiments.communication_lab."""
import argparse
import json
import platform
from datetime import datetime
from pathlib import Path

from . import faults, hybrid, knowledge, parallel, pressure, transport
from .common import Trace, check, encode
from .report import render


def main():
    parser = argparse.ArgumentParser(description="通信实验，默认离线")
    offline = ["transport", "knowledge", "parallel", "faults", "pressure"]
    parser.add_argument("--cases", nargs="+", choices=offline + ["live", "paired", "hybrid"], default=offline)
    parser.add_argument("--waves", type=int, default=1, help="每种压力配置在同一数据库重复的轮数")
    parser.add_argument("--mixed", action="store_true", help="压力测试轮换三种原生后端标记，使用模拟节点")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--scale", type=float, default=0.05)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--report-only", action="store_true", help="只读取已有结果，需指定 --out")
    args = parser.parse_args()
    if args.report_only:
        if not args.out:
            parser.error("请指定 --out")
        render(args.out)
        return
    if not (args.rounds > 0 and args.repeats > 0 and args.waves > 0 and 0.001 <= args.scale <= 1):
        parser.error("轮数须为正，时间倍率范围 0.001 至 1")
    folder = args.out or Path("experiments/results") / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    folder.mkdir(parents=True, exist_ok=False)
    config = dict(seed=args.seed, rounds=args.rounds, messages_per_direction=44, repeats=args.repeats,
                  scale=args.scale, waves=args.waves, mixed=args.mixed, python=platform.python_version(),
                  cases=list(dict.fromkeys(args.cases)))
    (folder/"config.json").write_text(encode(config), encoding="utf-8")
    failures = []
    for case in config["cases"]:
        print("开始", case, folder, flush=True)
        path = folder/case
        path.mkdir()
        try:
            with (path/"events.jsonl").open("w", encoding="utf-8") as f:
                log = Trace(f)
                if case == "transport":
                    metrics = transport.run(log, args.seed, args.rounds)
                elif case == "hybrid":
                    metrics = hybrid.run(log, args.rounds)
                elif case == "parallel":
                    metrics = parallel.run(log, args.repeats, args.scale)
                elif case == "faults":
                    metrics = faults.run(log)
                elif case == "pressure":
                    metrics = pressure.run(log, args.waves, args.mixed)
                else:
                    metrics = knowledge.run(path, log, args.seed, live=case in ("live", "paired"), paired=case == "paired")
            (path/"metrics.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
            if case == "transport":
                for item in metrics.values():
                    check(item["read"] == item["sent"] == args.rounds*528 and
                          not any(item[k] for k in transport.ERRORS), item)
            if case == "knowledge":
                check([m["correct"] for m in metrics.values()] == [20,100,20,100,100], metrics)
            if case == "faults" and metrics["passed"] != len(metrics["rows"]):
                failures.append((case, "failed scenarios"))
        except Exception as exc:
            failures.append((case, type(exc).__name__))
            (path/"error.txt").write_text(type(exc).__name__, encoding="utf-8")
            print("失败", case, type(exc).__name__, flush=True)
    render(folder)
    print(folder/"report.md")
    if failures:
        raise SystemExit(str(failures))


if __name__ == "__main__":
    main()
