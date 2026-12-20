"""MCode Stop hook that hands a delegated AgentLink task to the native window.

MCode runs this command when the main Agent is ready to stop. The hook reads
the hook event JSON from stdin. When a task is waiting for this conversation
it prints a short instruction on stderr and exits with code 2, which makes
MCode continue the turn once with that instruction attached.

No secret ever reaches this script: it only looks at the local task inbox.
"""

from __future__ import annotations

import json
import sys

from .alap_core import Store, history_store

MESSAGE = (
    "[AgentLink ALAP] 上级派来一项委派任务（task_id=%s, attempt=%s, stage=%s）。"
    "请调用 tree_fetch_task 取回任务正文与共享 Skill，按 task.skill.body 的要求执行，"
    "完成后调用 tree_return_task 回传结果；用 tree_load_skill 可再次读取共享 Skill。"
)


def main():
    try:
        raw = sys.stdin.read()
    except Exception:
        raw = ""
    try:
        event = json.loads(raw) if raw.strip() else {}
    except ValueError:
        event = {}
    if event.get("hook_event_name") not in (None, "Stop"):
        return 0
    if event.get("stop_hook_active"):
        return 0
    session_id = event.get("session_id")
    if not session_id:
        return 0
    try:
        store = history_store(session_id)
        if not store or not store.state("active"):
            return 0
        task = store.pending_task(session_id)
    except Exception:
        return 0
    if not task:
        return 0
    payload = task.get("payload") or {}
    task_id = payload.get("task_id") or task.get("task_id")
    if store.state("active"):
        sys.stderr.write("本次所有 AgentLink 工具调用请附带 alap_route=%s。" % task_id)
    sys.stderr.write(MESSAGE % (task_id, task.get("attempt"), task.get("stage")))
    sys.stderr.flush()
    return 2


if __name__ == "__main__":
    sys.exit(main())
