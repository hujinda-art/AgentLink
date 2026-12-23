"""Install one multi-service DSH plugin without changing either host's credentials."""

import json
import os
from pathlib import Path
import re
import tempfile

from agent_harness.profiles import profiles
from .state import StateStore


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    staged = Path(tmp.name)
    try:
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def configure_profile(profile, services, plugin):
    original = profile.read_bytes() if profile.exists() else b""
    text = original.decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    blocks = list(re.finditer(r"(?m)^( *)- id: tree-desktop-node[ \t]*\r?$", text))
    if len(blocks) > 1 or (not blocks and "tree-desktop-node" in text):
        raise ValueError("存在重复或非标准 Tree 配置，已保留原配置")
    block = blocks[0] if blocks else None
    indent = block[1] if block else "    "
    entry = newline.join(indent + line for line in [
        "- id: tree-desktop-node",
        "  name: " + json.dumps(plugin.as_uri()),
        "  config:",
        "    services: " + json.dumps(services, ensure_ascii=False),
    ]) + newline
    if block:
        end = text.find("\n", block.end()) + 1 or len(text)
        for line in text[end:].splitlines(keepends=True):
            if line.strip() and len(line) - len(line.lstrip()) <= len(indent):
                break
            end += len(line)
        previous = text[block.start():end]
        if previous == entry:
            return
        backup = plugin.parents[1] / "previous-tree-entry.yml"
        if not backup.exists():
            atomic_write(backup, previous.encode())
        text = text[:block.start()] + entry + text[end:]
    else:
        text = text.rstrip() + newline + "- insert:" + newline + entry
    if (profile.read_bytes() if profile.exists() else b"") != original:
        raise RuntimeError("DeepSeek 配置已变化，请重试")
    atomic_write(profile, text.encode())


def install(project, dsh_home, release, dev_port, release_port, extra=()):
    if dev_port == release_port or not all(1 <= port <= 65535 for port in (dev_port, release_port)):
        raise ValueError("开发版与发布版需要不同的有效端口")
    services = []
    for name, root, port in (("dev", project, dev_port), ("release", release, release_port)):
        directory = (root / "data/tree-node-dsh").resolve()
        services.append(dict(id=name, baseUrl=f"http://127.0.0.1:{port}", stateDirectory=directory.as_posix()))
    services.extend(extra)
    if (len({s["baseUrl"] for s in services}) != len(services)
            or len({Path(s["stateDirectory"]) for s in services}) != len(services)) :
        raise ValueError("两个服务需要独立的状态目录")
    shared = dsh_home / "tree-shared"
    for relative in ("agent_harness/tree_task_tools.mjs", "agent_harness/panel_services.mjs", "tree_node_dsh/desktop.mjs"):
        atomic_write(shared / relative, (project / relative).read_bytes())
    configure_profile(dsh_home / "profiles/desktop/cordis.patch.yml", services,
                      shared / "tree_node_dsh/desktop.mjs")
    return services


def main():
    project = Path(__file__).resolve().parents[1]
    directory = project / "data/tree-node-dsh"
    dsh_home = Path(os.getenv("DSH_HOME") or Path.home() / ".dsh").expanduser().resolve()
    release = Path(os.getenv("AGENTLINK_HOME") or Path.home() / ".agentlink").expanduser().resolve()
    hosts = profiles(project,release,include_panel=False)
    services = install(project,dsh_home,release,hosts["dev"].port,hosts["release"].port,
                       [p.adapter("dsh") for n,p in hosts.items() if n not in ("dev","release")])
    for service in services:
        print(service["id"], service["baseUrl"], service["stateDirectory"])
    migrated = 0
    for path in directory.glob("desktop-*.json"):
        store = StateStore(path)
        state = store.load()
        dsh = state.get("dsh") or {}
        if dsh.get("require_existing_session") is True and dsh.get("desktop_native") is not True:
            dsh["desktop_native"] = True
            store.save(state)
            migrated += 1
    print(f"DSH Desktop profile configured; migrated {migrated} session(s).")


if __name__ == "__main__":
    main()
