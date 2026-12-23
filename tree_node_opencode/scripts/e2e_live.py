"""Live acceptance helper for the OpenCode Tree adapter.

It uses the same Tree endpoints as the Codex Tree MCP:

1. register a fresh parent session;
2. bind the already-registered OpenCode child;
3. optionally send a user message into the OpenCode original session first;
4. delegate a read-only task and poll the parent's task status until a result
   arrives;
5. print the OpenCode transcript so the operator can confirm the same session
   saw the Tree wake-up and its reply.

Run from the repository root after the adapter has been registered and loaded::

    python -m tree_node_opencode.scripts.e2e_live --user-command-before

The script never changes the OpenCode model, directory, or permission rules.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from tree_node_opencode.opencode_api import OpenCodeClient, discover_service
from tree_node_opencode.tree_api import TreeAPIError, TreeClient

DEFAULT_INSTRUCTION = (
    "只读任务：请列出当前工作目录顶层的前 5 个条目名称，不要修改任何文件。"
    "完成后用 tree_return_task 回传一份简短清单。"
)
DEFAULT_USER_PROMPT = (
    "请运行 shell 命令 `Start-Sleep -Seconds 8`，然后只回复 USER-DONE。"
    "不要调用其他工具。"
)


def _load_state(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    token = data.get("tree", {}).get("token")
    session_id = data.get("opencode", {}).get("session_id")
    if not token or not session_id:
        raise SystemExit(f"状态文件缺少 Tree 凭据或 OpenCode 会话：{path}")
    return data


def _transcript(client, session_id, location, limit=20):
    messages = client.messages(session_id, location=location, limit=limit)
    rows = []
    for message in reversed(messages):
        if message.get("type") == "user":
            rows.append({"type": "user", "id": message.get("id"), "text": message.get("text")})
        elif message.get("type") == "assistant":
            text = " ".join(part.get("text", "") for part in message.get("content", [])
                            if part.get("type") == "text")
            tools = [part.get("name") for part in message.get("content", []) if part.get("type") == "tool"]
            rows.append({"type": "assistant", "id": message.get("id"), "text": text, "tools": tools})
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.getenv("TREE_BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--state-file", default="data/tree-node-opencode/state.json")
    parser.add_argument("--label", default="codex-acceptance-parent")
    parser.add_argument("--parent-file", default="data/tree-node-opencode/e2e-parent.json")
    parser.add_argument("--fresh-parent", action="store_true", help="忽略保存的上级会话，重新注册")
    parser.add_argument("--instruction", default=DEFAULT_INSTRUCTION)
    parser.add_argument("--expect-result", help="逐字校验实际回包正文，可用于验证 Unicode 文本")
    parser.add_argument("--user-command-before", action="store_true",
                        help="先从 OpenCode 原会话发一个 8 秒的用户回合，再委托")
    parser.add_argument("--timeout", type=float, default=180.0)
    args = parser.parse_args(argv)

    state = _load_state(args.state_file)
    child = state["tree"]
    native = state["opencode"]
    service = discover_service()
    if not service:
        raise SystemExit("没有找到 OpenCode 本机服务登记")
    opencode = OpenCodeClient.from_service(service)

    parent_file = Path(args.parent_file)
    saved_parent = None
    if parent_file.exists() and not args.fresh_parent:
        try:
            saved_parent = json.loads(parent_file.read_text(encoding="utf-8"))
        except ValueError:
            saved_parent = None
    if saved_parent and saved_parent.get("token") and saved_parent.get("session_id"):
        parent = TreeClient(args.base_url, saved_parent["token"])
        parent_session = saved_parent["session_id"]
        print(f"复用 Tree 上级会话：{parent_session}")
    else:
        parent = TreeClient(args.base_url)
        registered = parent.register(args.label + "-" + datetime.now().strftime("%H%M%S"))
        parent.token = registered["token"]
        parent_session = registered["session_id"]
        parent_file.parent.mkdir(parents=True, exist_ok=True)
        parent_file.write_text(json.dumps({"session_id": parent_session, "token": parent.token},
                                          ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        parent.bind(child["token"])
    except TreeAPIError as exc:
        if exc.status != 409:
            raise
        child_view = TreeClient(args.base_url, child["token"]).inbox()
        if child_view.get("parent_id") != parent_session:
            raise SystemExit("OpenCode 子节点已绑定到另一个上级；请先在 Tree 面板解除原绑定后重试") from exc
        print("已存在同一上级绑定，继续使用")
    print(json.dumps({
        "parent_tree_session": parent_session,
        "child_tree_session": child["session_id"],
        "opencode_session": native["session_id"],
    }, ensure_ascii=False, indent=2))

    user_item = None
    if args.user_command_before:
        user_item = opencode.prompt(native["session_id"], DEFAULT_USER_PROMPT,
                                    delivery="queue", location=native["workspace"])
        print(f"已向 OpenCode 原会话发送用户回合：{user_item.get('id')}")

    delegated = parent.delegate(child["session_id"], args.instruction)
    task_id = delegated["task_id"]
    print(f"Tree 委托已排队：{task_id}")

    deadline = time.monotonic() + args.timeout
    status = None
    while time.monotonic() < deadline:
        reply = parent.task_status(task_id)
        status = reply.get("status")
        if status in ("completed", "failed", "declined", "needs_clarification", "timeout",
                      "queue_timeout", "delivery_timeout", "clarification_limit", "overall_timeout"):
            print(f"Tree 状态：{status}")
            break
        time.sleep(2)
    else:
        raise SystemExit("等待 Tree 回包超时")

    final = parent.task_status(task_id, acknowledge=True)
    print(json.dumps(final, ensure_ascii=False, indent=2))
    print("OpenCode 原会话最近消息：")
    time.sleep(3)
    print(json.dumps(_transcript(opencode, native["session_id"], native["workspace"]),
                     ensure_ascii=False, indent=2))
    if final.get("status") not in ("completed",):
        raise SystemExit(1)
    result = final.get("result") or {}
    content = result.get("output") or result.get("reason") or result.get("question") or ""
    if not content:
        raise SystemExit("Tree 回包没有正文")
    print("Tree 回包正文：")
    print(content)
    if args.expect_result is not None and content != args.expect_result:
        raise SystemExit("Tree 回包正文与预期不同")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
