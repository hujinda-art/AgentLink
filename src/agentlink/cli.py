"""Local host and MCP console entry points."""
import argparse
import sqlite3
import sys
from importlib.metadata import version
from pathlib import Path

from . import service
from .host.config import HOME, ENV_PATH, database, load_env, port


def main():
    if sys.argv[1:2] == ["mcp"]:
        del sys.argv[1]
        from .mcp import main as run_mcp
        return run_mcp()

    parser = argparse.ArgumentParser(prog="agentlink")
    parser.add_argument("--version", action="version", version=version("agentlink-local"))
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("serve", "前台运行"), ("start", "后台启动"), ("restart", "重启服务")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--port", type=int, help="指定端口，0 表示自动分配")
    for name, help_text in (("init", "初始化配置"), ("stop", "停止当前实例"), ("status", "检查服务状态"),
                            ("doctor", "检查环境和数据"), ("paths", "显示目录"), ("mcp", "启动 stdio MCP")):
        commands.add_parser(name, help=help_text)
    commands.add_parser("link-dev", help="关联受信任的开发版源码目录").add_argument("root", type=Path)
    commands.add_parser("unlink-dev", help="解除开发版关联，不停止已有进程")
    commands.add_parser("ui", help="启动或复用服务并打开 Harness 管理页")
    for name in ("install", "uninstall", "integrations"):
        command = commands.add_parser(name, help={"install": "安装接入组件", "uninstall": "恢复安装前配置",
                                                  "integrations": "检查客户端接入配置"}[name])
        targets = command.add_mutually_exclusive_group(required=name == "uninstall")
        targets.add_argument("target", nargs="?", choices=("codex", "dsh", "opencode"))
        targets.add_argument("--all", action="store_true", help="自动选择检测到或已管理的客户端")
        command.add_argument("--user-home", type=Path, help="在指定用户根目录下配置，忽略客户端路径环境变量")
        if name != "integrations":
            command.add_argument("--dry-run", action="store_true", help="只预览变更")
        if name == "install":
            command.add_argument("--replace", action="store_true", help="备份并接管已有同名注册和 Skill")
    args = parser.parse_args()
    requested = getattr(args, "port", None)
    if requested is not None and not 0 <= requested <= 65535:
        parser.error("端口应在 0 到 65535 之间")
    try:
        if args.command in ("install", "uninstall", "integrations"):
            from .integrations import run
            return run(args)
        if args.command in ("link-dev", "unlink-dev"):
            from .host.instances import link_dev
            link_dev(getattr(args, "root", None))
            print("开发版关联已更新，请刷新面板")
            return 0
        return execute(args.command, requested)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, f"AgentLink  {exc}\n")


def execute(command, requested):
    # Even a damaged .env should not prevent stopping an existing instance.
    if command == "stop":
        print("服务已停止" if service.stop() else "服务未运行")
        return 0
    if command == "status":
        state = service.live()
        if state:
            print(service.describe(state))
            return 0
        print("宿主未响应" if service.locked() else "服务未运行")
        return 1
    if command == "init":
        service.initialize()
        print("配置已就绪", ENV_PATH)
        return 0
    load_env()
    if command == "ui":
        return open_panel()
    if command == "doctor":
        from .diagnostics import doctor
        return doctor()
    if command == "paths":
        root = Path(__file__).resolve().parent
        print(f"Home: {HOME}\nDatabase: {database()}\nPreferred port: {port()}")
        for item in ("skills", "dsh/desktop.mjs", "opencode/plugin"):
            print(root / item)
        return 0
    port()  # Validate before stopping a healthy instance.
    if command == "serve":
        from .host.server import main as serve_local
        serve_local(requested)
        return 0
    with service.exclusive(HOME / "control.lock"):
        if command == "restart":
            service.stop()
        print(service.describe(service.start(requested)))
    return 0


def open_panel():
    """GUI entry point, including the Windows console-free launcher."""
    import webbrowser
    try:
        load_env()
        port()
        with service.exclusive(HOME / "control.lock"):
            state = service.start()
        if state.get("version") != version("agentlink-local"):
            raise RuntimeError("正在运行其他版本的 AgentLink，请先结束协作并停止旧版服务，再打开管理页")
        address = f"http://127.0.0.1:{state['port']}/tree-panel"
        if not (HOME / "setup.done").is_file():
            address += "/harness"
        if sys.stdout:
            print(address)
        if not webbrowser.open(address):
            raise OSError("请用浏览器打开 " + address)
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        if sys.stderr:
            print(exc, file=sys.stderr)
        elif sys.platform == "win32":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, str(exc), "AgentLink", 16)
        return 1
