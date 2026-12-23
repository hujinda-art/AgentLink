"""Live end-to-end check against a running Tree server (default 127.0.0.1:8000).

The script plays the role of a Tree *parent* session over the documented HTTP
surface: it registers, binds the DSH child node, delegates read-only tasks,
starts the adapter (twice, to prove restart + session resume), and reads the
real replies back from the parent's own task status.  Nothing in the Tree
project is modified; the created sessions and tasks are ordinary API records.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from tree_node_dsh.tree_api import TreeAPIError, TreeClient

PROJECT = Path(__file__).resolve().parents[2]
DEFAULT_TASK = (
    "只读检查：列出当前工作区顶层的文件和目录名（最多 12 个），"
    "并用一句话说明 Tree 服务 POST /sessions/claim 的作用。不要修改任何文件。"
)
TERMINAL = {"completed", "failed", "declined", "needs_clarification",
            "timeout", "overall_timeout", "delivery_timeout", "cancelled"}


def _python():
    return sys.executable


def _wait(proc, timeout):
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description="Tree × DSH 子节点联调")
    parser.add_argument("--base-url", default=os.getenv("TREE_BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--instruction", default=DEFAULT_TASK)
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--rounds", type=int, default=2, help="连续任务轮数（验证重启与 DSH 会话恢复）")
    parser.add_argument("--state-dir", default=str(PROJECT / "data" / "tree-node-dsh" / "e2e"))
    parser.add_argument("--dsh-cwd", default=str(PROJECT))
    parser.add_argument("--dsh-model", default="deepseek-account/deepseek-flash")
    parser.add_argument("--keep", action="store_true", help="结束后保留父子绑定")
    args = parser.parse_args(argv)

    base = TreeClient(args.base_url)
    print(f"[1/7] Tree 服务在线：{json.dumps(base.health(), ensure_ascii=False)}")

    state_dir = Path(args.state_dir)
    if state_dir.exists():
        shutil.rmtree(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    state_file = state_dir / "state.json"
    stamp = time.strftime("%H%M%S")

    identity = json.loads(subprocess.run(
        [_python(), "-m", "tree_node_dsh", "--print-identity",
         "--base-url", args.base_url, "--label", f"dsh-node-{stamp}",
         "--state-file", str(state_file), "--dsh-cwd", args.dsh_cwd],
        cwd=PROJECT, check=True, capture_output=True, text=True, encoding="utf-8",
    ).stdout.strip().splitlines()[-1])
    child_id, child_token = identity["session_id"], identity["token"]
    print(f"[2/7] 子节点已登记：session_id={child_id}")

    parent = base.request("POST", "/sessions", {"label": f"codex-main-e2e-{stamp}"})
    parent_client = TreeClient(args.base_url, parent["token"])
    print(f"[3/7] 上级会话已登记：session_id={parent['session_id']}（走与 Codex Tree 适配器相同的 HTTP 接口）")
    parent_client.request("POST", "/sessions/bind", {"child_token": child_token})
    print("[4/7] 父子绑定完成")

    request_ids = []
    session_lines = []
    ok = True
    for round_index in range(1, args.rounds + 1):
        instruction = f"{args.instruction}\n（第 {round_index} 轮，来自上级会话）"
        request_id = f"e2e-{stamp}-{round_index}-{os.getpid()}"
        request_ids.append(request_id)
        log_path = state_dir / f"adapter-round{round_index}.log"
        log = log_path.open("w", encoding="utf-8")
        view = {"status": "error", "attempt": 0, "stage": 0, "result": {}}
        status = None
        adapter = subprocess.Popen(
            [_python(), "-m", "tree_node_dsh", "--base-url", args.base_url,
             "--label", f"dsh-node-{stamp}", "--state-file", str(state_file),
             "--dsh-cwd", args.dsh_cwd, "--dsh-model", args.dsh_model, "--max-tasks", "1",
             "--poll-interval", "1", "--log-level", "INFO"],
            cwd=PROJECT, stdout=log, stderr=subprocess.STDOUT, text=True,
        )
        try:
            # The Tree host refuses to dispatch to a known-offline node, so the
            # adapter must be up (presence online) before the parent delegates.
            if not _wait_online(parent_client, child_id, 30):
                print("[!] 子节点未在 30 秒内上线")
                ok = False
                break
            dispatched = parent_client.request("POST", "/sessions/delegate", {
                "child_id": child_id, "instruction": instruction,
                "context": json.dumps({"workspace": args.dsh_cwd, "mode": "read-only"}, ensure_ascii=False),
                "request_id": request_id,
            })
            task_id = dispatched["task_id"]
            print(f"[5/7] 第 {round_index} 轮已派发 task_id={task_id} request_id={request_id}")
            status, view = _await_task(parent_client, task_id, args.timeout)
        except TreeAPIError as exc:
            print(f"[!] 第 {round_index} 轮派发/等待失败：{exc.message}")
            ok = False
        finally:
            log.close()
            _wait(adapter, 30)

        text = log_path.read_text(encoding="utf-8", errors="replace")
        session_line = next((line for line in text.splitlines()
                             if "已恢复 DSH 会话" in line or "已创建 DSH 会话" in line), "")
        session_lines.append(session_line)
        result = view.get("result") or {}
        output = result.get("output") or result.get("reason") or result.get("question") or ""
        print(f"[6/7] 第 {round_index} 轮上级读取回包：status={status} attempt={view['attempt']} stage={view['stage']}")
        for line in (output.splitlines() or [""])[:12]:
            print("        " + line)
        print(f"       DSH 会话：{session_line or '（日志缺少会话行）'}")
        if status != "completed" or not output.strip():
            ok = False

    # Idle check: a fresh adapter start with no queued task must not post anything.
    idle_log = state_dir / "adapter-idle.log"
    with idle_log.open("w", encoding="utf-8") as log:
        idle = subprocess.Popen(
            [_python(), "-m", "tree_node_dsh", "--base-url", args.base_url,
             "--label", f"dsh-node-{stamp}", "--state-file", str(state_file),
             "--dsh-cwd", args.dsh_cwd, "--dsh-model", args.dsh_model, "--once", "--log-level", "INFO"],
            cwd=PROJECT, stdout=log, stderr=subprocess.STDOUT, text=True,
        )
        idle_code = _wait(idle, 60)
    idle_text = idle_log.read_text(encoding="utf-8", errors="replace")
    idle_ok = idle_code == 0 and "领取任务 task_id=" not in idle_text
    print(f"[7/7] 无待办检查：适配器退出码={idle_code}，未领取任务={idle_ok}")

    state = json.loads(state_file.read_text(encoding="utf-8"))
    identity_kept = state.get("tree", {}).get("session_id") == child_id
    dsh_ids = {line.split("会话", 1)[-1].strip() for line in session_lines if line}
    resumed = sum(1 for line in session_lines if "已恢复" in line)
    print(f"      身份复用：Tree session_id 未变={identity_kept}；"
          f"DSH 会话 {'复用' if len(dsh_ids) == 1 else '发生切换'}：{sorted(dsh_ids)}；"
          f"第 2 轮起恢复次数={resumed}")

    if not args.keep:
        try:
            parent_client.request("POST", "/sessions/unbind", {"child_token": child_token})
            print("[cleanup] 已解除父子绑定")
        except TreeAPIError as exc:
            print(f"[cleanup] 解除绑定失败：{exc.message}")

    if ok and idle_ok and identity_kept and (args.rounds < 2 or resumed >= 1):
        print("[OK] 验收通过：注册/复用身份 → 领取 → 本机 DSH 执行 → 回传 → 上级读取真实回包；"
              "重启后 DSH 会话恢复；无待办时保持空闲。")
        return 0
    print("[FAIL] 验收未全部通过")
    return 1


def _wait_online(client, child_id, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            catalog = client.request("GET", "/sessions/catalog")
        except TreeAPIError:
            time.sleep(0.5)
            continue
        for entry in catalog.get("sessions", []):
            if entry.get("session_id") == child_id:
                if (entry.get("presence") or {}).get("status") == "online":
                    return True
        time.sleep(0.5)
    return False


def _await_task(parent_client, task_id, timeout):
    status = None
    deadline = time.time() + timeout
    while time.time() < deadline:
        view = parent_client.task_status(task_id)
        if view["status"] != status:
            status = view["status"]
            print(f"      任务状态：{status}")
        if status in TERMINAL:
            return status, view
        time.sleep(1.0)
    return status, parent_client.task_status(task_id)


if __name__ == "__main__":
    sys.exit(main())
