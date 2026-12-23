"""Install local router configuration without copying any service credentials."""
import json
import os
import re
from pathlib import Path

from tree_node_dsh.install_desktop import atomic_write
from agent_harness.profiles import profiles

ROOT = Path(__file__).resolve().parent
HOME = Path.home()
SHARED = HOME / ".agentlink-router"
CODEX = Path(os.getenv("CODEX_HOME") or HOME / ".codex")
RELEASE = Path(os.getenv("AGENTLINK_HOME") or HOME / ".agentlink")


def update(path, data, backup):
    if path.exists() and path.read_bytes() == data.encode("utf8"):
        return
    if path.exists() and not (SHARED / backup).exists():
        atomic_write(SHARED / backup, path.read_bytes())
    atomic_write(path, data.encode("utf8"))


def codex(services):
    cfg = SHARED / "services.json"
    atomic_write(cfg, json.dumps(services, indent=2).encode())
    path = CODEX / "config.toml"
    old = path.read_text(encoding="utf-8-sig")
    header = "[mcp_servers.tree_desktop]"
    text = (header + "\ncommand = " + json.dumps(str(ROOT / ".venv/Scripts/python.exe")) +
            "\nargs = [" + json.dumps(str(ROOT / "desktop_router.py")) + "]\n" +
            "env = { AGENTLINK_ROUTER = " + json.dumps(str(cfg)) + " }\n\n")
    old = re.sub(r"(?ms)^\[mcp_servers\.tree_desktop\.env\].*?(?=^\[|\Z)", "", old)
    pattern = r"(?ms)^\[mcp_servers\.tree_desktop\].*?(?=^\[|\Z)"
    new = re.sub(pattern, lambda _: text, old) if header in old else old.rstrip()+"\n\n"+text
    import tomllib
    tomllib.loads(new)
    update(path, new, "codex.original.toml")
    skills = HOME / ".agents/skills"
    skills.mkdir(parents=True, exist_ok=True)
    for kind in ("tree", "graph", "hybrid"):
        name = kind+"-session-collaboration"
        src = skills / name
        dest = SHARED / "previous-skills" / name
        if src.exists() and src.resolve() == (ROOT / ".agents/skills" / name).resolve() and not dest.exists():
            dest.parent.mkdir(parents=True,exist_ok=True)
            src.rename(dest)
    entry = skills / "agent-collaboration"
    if entry.resolve() != (ROOT / ".agents/skills/agent-collaboration").resolve():
        if entry.resolve() != entry.absolute():
            raise ValueError("已有外部入口软链接，请保留其内容并检查路径")
        update(entry / "SKILL.md", (ROOT / "router-skill.md").read_text(encoding="utf8"), "skill.original.md")
    elif not (SHARED / "previous-skills/agent-collaboration").exists():
        (SHARED / "previous-skills").mkdir(parents=True, exist_ok=True)
        entry.rename(SHARED / "previous-skills/agent-collaboration")
        atomic_write(entry / "SKILL.md", (ROOT / "router-skill.md").read_bytes())


def opencode(services):
    config = Path(os.getenv("XDG_CONFIG_HOME") or HOME / ".config") / "opencode/opencode.json"
    obj = json.loads(config.read_text(encoding="utf-8-sig")) if config.exists() else {}
    plugins = obj.setdefault("plugins", [])
    options = []
    for name, item in services.items():
        options.append({"id": name, "stateDirectory": (Path(item["state_root"]) / "tree-node-opencode").as_posix(),
                        "baseUrl": "http://127.0.0.1:" + str(services[name]["port"])})
    entry = {"package": (SHARED / "tree_node_opencode/plugin").as_uri(), "options": {"services": options}}
    indices = []
    for i, value in enumerate(plugins):
        uri = value.get("package") if isinstance(value, dict) else value
        if isinstance(uri, str) and uri.rstrip("/").endswith(("/agentlink/opencode/plugin", "/tree_node_opencode/plugin")):
            indices.append(i)
    if len(indices) > 1:
        raise ValueError("检测到多个 OpenCode 协作插件，已停止写入")
    if indices:
        plugins[indices[0]] = entry
    else:
        plugins.append(entry)
    for relative in ("tree_node_opencode/plugin/index.js", "tree_node_opencode/plugin/core.mjs",
                     "agent_harness/tree_task_tools.mjs", "agent_harness/panel_services.mjs"):
        atomic_write(SHARED / relative, (ROOT / relative).read_bytes())
    atomic_write(SHARED / "tree_node_opencode/plugin/package.json", b'{"type":"module","main":"index.js"}')
    update(config, json.dumps(obj, ensure_ascii=False, indent=2)+"\n", "opencode.original.json")


if __name__ == "__main__":
    services = {name:dict(port=p.port,database=str(p.database),state_root=str(p.home/"data"))
                for name,p in profiles(ROOT, RELEASE, include_panel=False).items()}
    codex(services)
    opencode(services)
