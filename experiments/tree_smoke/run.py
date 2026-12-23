"""Run a question set through the Tree and replace that set's previous test trace."""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from time import monotonic

from agent_harness.config import load_env, tree_stage_timeout
from agent_harness.model import Model
from agent_tree import NeedsClarification, StageTimeout, create_question_tree


QUESTIONS_PATH = Path(__file__).with_name("questions.json")
TRACE_PATH = Path(__file__).resolve().parents[2] / "data" / "tree-smoke" / "trace.jsonl"
QUESTION_SETS = {
    "smoke": (QUESTIONS_PATH, TRACE_PATH),
    "analysis": (QUESTIONS_PATH.with_name("analysis_questions.json"),
                 TRACE_PATH.with_name("analysis-trace.jsonl")),
}


def make_mock_model(expected):
    def generate(system, task):
        if system.startswith("你是主助手 main。"):
            return expected
        if system.startswith("你是分析主管 analyst。"):
            if "起草分析提纲" in task:
                return "模拟提纲：先识别题目条件，再核对答案。"
            return f"模拟分析：本题的参考答案为 {expected}。"
        if system.startswith("你是资料整理助手 researcher。"):
            return f"模拟资料：参考答案为 {expected}。"
        return "模拟检查：按原问题要求的格式作答。"

    return generate


def run_cases(cases, trace_path, model=None):
    trace_path.parent.mkdir(parents=True, exist_ok=True)
    lock = Lock()
    failures = 0
    with trace_path.open("w", encoding="utf-8") as trace:
        def write_event(event):
            record = {"timestamp": datetime.now(timezone.utc).isoformat(), **event}
            with lock:
                trace.write(json.dumps(record, ensure_ascii=False) + "\n")
                trace.flush()

        write_event({"event": "suite_started", "mode": "live" if model else "mock", "cases": len(cases)})
        for case in cases:
            case_id = case["id"]
            print(f"Running {case_id}...", flush=True)

            def emit(event):
                write_event({"case_id": case_id, **event})

            emit({"event": "case_started", "question": case["question"], "expected": case["expected"]})
            started = monotonic()
            generate = model.answer if model else make_mock_model(case["expected"])
            skill_tool = model.answer_with_skill_tool if model and model.supports_skill_tools else None
            try:
                with create_question_tree(
                    generate, generate_with_skill_tool=skill_tool, stage_timeout=tree_stage_timeout()
                ) as tree:
                    answer = tree.run(case["question"], on_event=emit)
            except StageTimeout as exc:
                failures += 1
                emit({"event": "case_timeout", "agent_id": exc.agent_id, "stage_index": exc.stage_index,
                      "elapsed_seconds": monotonic() - started})
            except NeedsClarification as exc:
                failures += 1
                emit({"event": "case_needs_clarification", "question": exc.question,
                      "elapsed_seconds": monotonic() - started})
            except Exception as exc:
                failures += 1
                emit({"event": "case_failed", "error_type": type(exc).__name__,
                      "elapsed_seconds": monotonic() - started})
            else:
                emit({"event": "case_finished", "answer": answer,
                      "elapsed_seconds": monotonic() - started})
        write_event({"event": "suite_finished", "failures": failures})
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Use the configured real model")
    parser.add_argument("--suite", choices=QUESTION_SETS, default="smoke", help="Question set to run")
    args = parser.parse_args()
    model = None
    if args.live:
        load_env()
        model = Model()
        if model.backend != "openai_compatible":
            parser.error("--live requires AGENT_MODEL_BACKEND=openai_compatible")
    questions_path, trace_path = QUESTION_SETS[args.suite]
    cases = json.loads(questions_path.read_text(encoding="utf-8"))
    failures = run_cases(cases, trace_path, model=model)
    print(f"Finished {len(cases)} cases. Execution failures: {failures}.")
    print(f"Trace: {trace_path}")
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
