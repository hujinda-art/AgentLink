"""Command line entry point for the DeepSeek Harness Tree child node."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import signal
import sys
import threading
from pathlib import Path

from .acp import AcpClient, AcpError
from .agent_runner import DshRunner
from agentlink.host.config import HOME, load_env
from agentlink.service import discover_port
from .state import StateStore
from .tree_api import TreeAPIError, TreeClient
from .worker import Worker

LOG = logging.getLogger("tree_node_dsh")

DEFAULT_STATE = HOME / "data" / "tree-node-dsh" / "state.json"
KNOWN_DSH = [
    Path(os.environ["LOCALAPPDATA"]) / "Programs" / "DeepSeek Harness" / "resources" / "runtime" / "cli" / "bin" / "dsh.cmd"
] if os.getenv("LOCALAPPDATA") else []


def resolve_dsh_command(explicit):
    if explicit:
        return explicit
    env = os.getenv("DSH_CLI", "").strip()
    if env:
        return env
    found = shutil.which("dsh") or shutil.which("dsh.cmd")
    if found:
        return found
    for candidate in KNOWN_DSH:
        if str(candidate) and candidate.exists():
            return str(candidate)
    raise SystemExit("找不到 dsh 命令。请指定 --dsh-command 或设置 DSH_CLI。")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m agentlink.dsh",
        description="把当前机器上的 DeepSeek Harness 接入 Tree，作为可领取委托并回传的子节点。")
    parser.add_argument("--base-url", default=os.getenv("TREE_BASE_URL"),
                        help="Tree 服务地址，默认自动发现本机宿主")
    parser.add_argument("--label", default=os.getenv("TREE_NODE_LABEL", "dsh-node"),
                        help="注册到 Tree 的节点名称（首次注册时使用）")
    parser.add_argument("--state-file", default=str(DEFAULT_STATE),
                        help="保存 Tree 身份、DSH 会话和未送达回包的状态文件")
    parser.add_argument("--backend", default=os.getenv("TREE_NODE_BACKEND", "deepseek-harness"),
                        help="通过 /sessions/runtime 登记的 Harness 类型")
    parser.add_argument("--model-name", default=os.getenv("TREE_NODE_MODEL", ""),
                        help="通过 /sessions/runtime 登记的模型名；默认取 --dsh-model 的模型部分")
    parser.add_argument("--dsh-command", default=None, help="dsh 可执行文件或 dsh.cmd 路径")
    parser.add_argument("--dsh-arg", action="append", default=[], dest="dsh_args",
                        help="传给 dsh 启动器的额外参数（可重复，位于 --profile 之前）")
    parser.add_argument("--dsh-profile", default="acp", help="ACP profile，默认 acp")
    parser.add_argument("--dsh-cwd", help="DSH 会话工作目录，默认复用已保存的目录或当前目录")
    parser.add_argument("--dsh-session-id", default=os.getenv("TREE_NODE_DSH_SESSION", ""),
                        help="严格恢复指定的 DSH 原会话，失败则报错")
    parser.add_argument("--dsh-model", default=os.getenv("TREE_NODE_DSH_MODEL") or None,
                        help="provider/model；默认保留原会话模型，新工作会话使用 deepseek-account/deepseek-flash")
    parser.add_argument("--reasoning-effort", default="", help="可选的 reasoning_effort")
    parser.add_argument("--permission", choices=("allow", "reject"), default="allow",
                        help="ACP 工具审批策略，默认 allow")
    parser.add_argument("--poll-interval", type=float, default=2.0, help="空闲时领取间隔秒数")
    parser.add_argument("--retry-interval", type=float, default=2.0, help="回传重试间隔秒数")
    parser.add_argument("--presence-interval", type=float, default=5.0, help="在线状态续约间隔秒数")
    parser.add_argument("--timeout-margin", type=float, default=5.0,
                        help="从阶段时限中预留给回传的秒数")
    parser.add_argument("--max-tasks", type=int, default=None, help="处理指定数量任务后退出")
    parser.add_argument("--once", action="store_true", help="只领取一次并处理，然后退出")
    parser.add_argument("--print-identity", action="store_true", help="注册或复用身份后打印并退出")
    parser.add_argument("--log-level", default="INFO",
                        choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    return parser


def main(argv=None):
    load_env()
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")

    store = StateStore(args.state_file)
    state = store.load()
    dsh_state = state.get("dsh") or {}
    if dsh_state.get("desktop_native") is True:
        LOG.error("此节点由 DeepSeek 桌面插件领取任务，请打开桌面端。")
        return 2
    session_id = args.dsh_session_id or dsh_state.get("session_id") or None
    require_existing = bool(args.dsh_session_id or dsh_state.get("require_existing_session"))
    workspace = str(Path(args.dsh_cwd or dsh_state.get("cwd") or os.getcwd()).resolve())

    command = resolve_dsh_command(args.dsh_command)
    model = args.dsh_model or (None if require_existing else "deepseek-account/deepseek-flash")
    model_name = args.model_name or (model.split("/", 1)[-1] if model else "")

    if not args.base_url:
        try:
            args.base_url = f"http://127.0.0.1:{discover_port()}"
        except OSError as exc:
            raise SystemExit(str(exc)) from exc
    client = TreeClient(args.base_url)
    acp = AcpClient(command, profile=args.dsh_profile, cwd=workspace, extra_args=args.dsh_args,
                    model=model, reasoning_effort=args.reasoning_effort or None,
                    session_id=session_id, permission=args.permission, require_existing_session=require_existing)
    runner = DshRunner(acp, safety_margin=args.timeout_margin, store=store, cwd=workspace)

    stop_event = threading.Event()

    def request_stop(signum, _frame):
        LOG.info("收到信号 %s，准备退出", signum)
        stop_event.set()

    for name in ("SIGINT", "SIGTERM"):
        if hasattr(signal, name):
            try:
                signal.signal(getattr(signal, name), request_stop)
            except (ValueError, OSError):
                pass

    worker = Worker(client, store, runner, label=args.label, backend=args.backend,
                    model_name=model_name, poll_interval=args.poll_interval,
                    retry_interval=args.retry_interval, presence_interval=args.presence_interval,
                    safety_margin=args.timeout_margin, once=args.once,
                    max_tasks=args.max_tasks, stop_event=stop_event,
                    workspace=workspace, requested_session_id=args.dsh_session_id)

    if args.print_identity:
        worker.ensure_identity()
        print(json.dumps({"session_id": worker.session_id, "token": client.token,
                          "label": args.label, "state_file": str(store.path)}, ensure_ascii=False))
        acp.close()
        return 0

    try:
        with store.worker_lock():
            if require_existing:
                store.update(dsh={"session_id": session_id, "cwd": workspace, "require_existing_session": True})
            worker.run()
    except (OSError, TreeAPIError, AcpError) as exc:
        LOG.error("无法运行 DeepSeek 适配器：%s", exc)
        return 2
    except KeyboardInterrupt:
        return 130
    finally:
        acp.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
