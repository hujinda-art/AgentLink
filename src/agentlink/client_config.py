"""Native configuration formats and resource locations."""
import copy
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
from urllib.parse import unquote

from .host.config import FLEET as HOME

ROOT = Path(__file__).resolve().parent
CLIENTS = ("codex", "dsh", "opencode")


def locations(user_home=None):
    home = user_home.absolute() if user_home else Path.home()

    def directory(key, default):
        value = None if user_home else os.getenv(key)
        return Path(value).expanduser().absolute() if value else default

    codex = directory("CODEX_HOME", home / ".codex")
    dsh = directory("DSH_HOME", home / ".dsh")
    oc = directory("XDG_CONFIG_HOME", home / ".config") / "opencode"
    configs = [oc / "opencode.json", oc / "opencode.jsonc"]
    files = {
        "codex": codex / "config.toml",
        "dsh": dsh / "profiles/desktop/cordis.patch.yml",
        "opencode": next((p for p in configs if p.exists()), configs[0]),
    }
    detected = {name for name, folder in zip(CLIENTS, (codex, dsh, oc))
                if folder.is_dir() or (not user_home and shutil.which(name))}
    return files, home / ".agents/skills", detected


def registration(name):
    if name == "codex":
        return {"command": sys.executable, "args": ["-m", "agentlink.mcp", "--harness", "codex", "--desktop-root"],
                "env": {"AGENTLINK_HOME": str(HOME)}}
    options = {"stateDirectory": (HOME / "data" / f"tree-node-{name}").as_posix()}
    if name == "dsh":
        return {"id": "tree-desktop-node", "name": (ROOT / "dsh/desktop.mjs").as_uri(), "config": options}
    return {"package": (ROOT / "opencode/plugin").as_uri(), "options": options}


def _codex(text, desired):
    import tomlkit
    document = tomlkit.parse(text)
    servers = document.get("mcp_servers", {})
    old = servers.get("tree_desktop")
    if desired is not None:
        if "mcp_servers" not in document:
            document["mcp_servers"] = tomlkit.table()
        document["mcp_servers"]["tree_desktop"] = desired
    elif old is not None:
        del servers["tree_desktop"]
    return old, tomlkit.dumps(document)


def _dsh(text, desired):
    from ruamel.yaml import YAML
    yaml = YAML()
    yaml.preserve_quotes = True
    doc = yaml.load(text)
    if doc is None:
        doc = []
    if not isinstance(doc, list):
        raise ValueError
    found = []
    for block in doc:
        if isinstance(block, dict) and isinstance(block.get("insert"), list):
            for index, item in enumerate(block["insert"]):
                if isinstance(item, dict) and item.get("id") == "tree-desktop-node":
                    found.append((block, index))
    if len(found) > 1:
        raise ValueError
    old = None
    if found:
        block, index = found[0]
        old = block["insert"][index]
        if desired is not None:
            block["insert"][index] = desired
        else:
            del block["insert"][index]
            if not block["insert"] and len(block) == 1:
                doc.remove(block)
    elif desired is not None:
        doc.append({"insert": [desired]})
    out = io.StringIO()
    yaml.dump(doc, out)
    return old, out.getvalue()


def _is_plugin(entry):
    uri = entry.get("package") if isinstance(entry, dict) else entry
    if not isinstance(uri, str):
        return False
    path = unquote(uri).replace("\\", "/").rstrip("/")
    return path.endswith(("/agentlink/opencode/plugin", "/tree_node_opencode/plugin"))


def _opencode(text, desired):
    # Only rewrite the plugin array. Compare whole documents to reject nested keys.
    import json5
    text = text if text.strip() else "{}\n"
    doc = json5.loads(text, allow_duplicate_keys=False)
    if not isinstance(doc, dict) or not isinstance(doc.get("plugins", []), list):
        raise ValueError
    if "plugin" in doc and "plugins" not in doc:
        raise ValueError
    expected = copy.deepcopy(doc)
    entries = expected.setdefault("plugins", [])
    indices = [i for i, entry in enumerate(entries) if _is_plugin(entry)]
    if len(indices) > 1:
        raise ValueError
    old = entries.pop(indices[0]) if indices else None
    if desired is not None:
        entries.insert(indices[0] if indices else 0, desired)
    if old == desired:
        return old, text
    array = json.dumps(entries, ensure_ascii=False, indent=2)
    pattern = r'(?:"plugins"|\bplugins\b)\s*:\s*(?=\[)' if "plugins" in doc else r"\{"
    for match in re.finditer(pattern, text):
        start = match.end()
        if "plugins" in doc:
            value, error, end = json5.parse(text, start=start, consume_trailing=False)
            if error or value != doc["plugins"]:
                continue
            if not indices and desired is not None:
                insert = json.dumps(desired, ensure_ascii=False) + ("," if value else "")
                candidate = text[:start + 1] + insert + text[start + 1:]
            else:
                candidate = text[:start] + array + text[end:]
        else:
            candidate = text[:start] + '\n  "plugins": ' + array + ("," if doc else "") + "\n" + text[start:]
        try:
            if json5.loads(candidate, allow_duplicate_keys=False) == expected:
                return old, candidate
        except ValueError:
            pass
    raise ValueError


def patch(name, raw, desired):
    try:
        text = (raw or b"").decode("utf-8-sig")
        old, result = {"codex": _codex, "dsh": _dsh, "opencode": _opencode}[name](text, desired)
        if old == desired:
            return old, raw
        if "\r\n" in text:
            result = result.replace("\r\n", "\n").replace("\n", "\r\n")
        encoding = "utf-8-sig" if raw and raw.startswith(b"\xef\xbb\xbf") else "utf-8"
        return old, result.encode(encoding)
    except Exception:
        # Parser errors can include lines with private provider settings.
        raise ValueError(f"{name} 配置无法安全合并，请检查文件格式、重复项和插件类型") from None
