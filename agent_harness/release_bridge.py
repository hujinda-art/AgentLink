"""Local CLI used by a linked AgentLink release. No paths are accepted over HTTP."""
import json
import sys

from .instances import manage
from .panel_switch import inventory, reserve
from .profiles import profiles


def run(action, name):
    if action == "list":
        return inventory(0)
    hosts = profiles()
    if action == "create" and name.startswith("dev"):
        target = reserve(name)
    elif action == "start" and name in hosts:
        target = hosts[name]
    else:
        raise ValueError("未知的开发版进程或操作")
    manage(target, "start", release_root=hosts["release"].home)
    return {"name": target.name, "port": target.port}


if __name__ == "__main__":
    try:
        output = run(*sys.argv[1:])
    except ValueError as exc:
        output = {"error": str(exc)}
    except (OSError, RuntimeError):
        output = {"error": "启动未确认，请刷新列表并检查实例端口及 data/tree-launch.log"}
    print(json.dumps(output))
