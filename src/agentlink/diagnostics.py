"""Read-only diagnostics. Do not enumerate conversations or print environment values."""
import shutil
import socket
import sqlite3
from contextlib import closing
from importlib.metadata import version
from pathlib import Path

from . import service, storage
from .host.config import HOME, database, port
from .sessions.collaboration_skill import load_session_skill


def doctor():
    print(f"AgentLink {version('agentlink-local')}  {HOME}")
    print(f"配置端口 {port()}  数据库 {database()}")
    ok = True
    state = service.live()
    if state:
        print(service.describe(state))
        if state["profile"] != service.profile_key():
            print("数据库配置已变更，请运行 agentlink restart")
            ok = False
    elif service.locked():
        print("异常  宿主锁被占用但健康检查失败")
        ok = False
    else:
        print("未运行  可使用 agentlink start")
        if port():
            with socket.socket() as probe:
                try:
                    probe.bind(("127.0.0.1", port()))
                except OSError:
                    print("配置端口不可用，启动时将自动选择空闲端口")
        if service.STATE.exists():
            print("发现失效的运行记录，下次启动将替换")
    rev = storage.inspect_database(database())
    if rev is not None:
        with closing(sqlite3.connect(database().resolve().as_uri() + "?mode=ro", uri=True)) as db:
            result = db.execute("PRAGMA quick_check").fetchone()[0]
        print(f"SQLite v{rev}  {result}")
        ok &= result == "ok"
    else:
        print("首次启动将创建数据库")
    for mode in ("tree", "graph", "hybrid"):
        print("Skill", load_session_skill(mode)["name"])
    root = Path(__file__).resolve().parent
    for relative in ("host/panel/index.html", "host/panel/panel.js", "host/panel/panel.css",
                     "host/panel/graph.js", "host/panel/harness.html", "host/panel/harness.css",
                     "host/panel/harness.js", "host/tree_task_tools.mjs", "dsh/desktop.mjs",
                     "opencode/plugin/core.mjs", "opencode/plugin/index.js"):
        if not (root / relative).is_file():
            print("缺少组件", relative)
            ok = False
    print("MCP SDK", version("mcp"))
    for name in ("codex", "dsh", "opencode", "node"):
        print(name, shutil.which(name) or "PATH 中未找到（可选）")
    from .integrations import report
    ok &= report()
    print("日志", service.LOG)
    return 0 if ok else 1
