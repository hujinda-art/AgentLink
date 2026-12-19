"""Frozen console worker. Only the entry points used by AgentLink are dispatched."""
import sys
from multiprocessing import freeze_support


def main():
    if sys.argv[1:2] == ["-m"]:
        module = sys.argv[2]
        del sys.argv[1:3]
    else:
        module = "agentlink"
    if module == "agentlink":
        from agentlink.cli import main as run
    elif module == "agentlink.mcp":
        from agentlink.mcp import main as run
    elif module == "agentlink.dsh":
        from agentlink.dsh.__main__ import main as run
    elif module == "agentlink.opencode":
        from agentlink.opencode.__main__ import main as run
    elif module == "agentlink.sessions":
        from agentlink.sessions.__main__ import main as run
    else:
        raise SystemExit("Unsupported AgentLink entry point")
    return run()


if __name__ == "__main__":
    freeze_support()
    raise SystemExit(main())
