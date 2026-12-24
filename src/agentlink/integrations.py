"""Reversible user-level client installation. Never launch or reconfigure a live client."""
import base64
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from .client_config import CLIENTS, ROOT, locations, patch, registration
from .host.config import FLEET as HOME
from .service import exclusive

RECEIPTS = HOME / "integrations"


def read(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def write(path, data):
    if data is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        out.write(data)
    try:
        if path.exists():
            temp.chmod(stat.S_IMODE(path.stat().st_mode))
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def check_path(path):
    # In particular, existing Codex skills may be junctions into a research checkout.
    for item in (path, path.parent):
        if item.is_symlink() or (os.name == "nt" and item.exists() and
                                 item.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError(f"不覆盖链接或目录联接，请先检查 {item}")


def encode(data):
    return base64.b64encode(data).decode("ascii") if data is not None else None


def decode(data):
    return base64.b64decode(data, validate=True) if data is not None else None


def targets(name, config, skills):
    yield config, None
    if name == "codex":
        for mode in ("tree", "graph", "hybrid"):
            rel = Path(mode + "-session-collaboration") / "SKILL.md"
            yield skills / rel, (ROOT / "skills" / rel).read_bytes()


def receipt(name):
    return RECEIPTS / (name + ".json")


def plan(name, config, skills, remove, replace, *, disable=False):
    record = receipt(name)
    check_path(record)
    saved = read(record)
    entries = json.loads(saved) if saved is not None else {}
    if not isinstance(entries, dict) or not all(isinstance(v, dict) and (
            v.get("borrowed") or {"original", "installed", "digest"} <= v.keys())
            for v in entries.values()):
        raise ValueError(f"无效安装记录 {record}")
    files = list(targets(name, config, skills))
    if saved is not None and set(entries) != {str(p) for p, _ in files}:
        raise ValueError(f"{name} 用户配置路径已变化，请使用安装时的用户目录卸载")
    if disable and not saved:
        raise ValueError("只能停用 AgentLink 管理的配置")
    if remove and not saved:
        return []
    if name == "opencode" and config.with_suffix(".json").exists() and config.with_suffix(".jsonc").exists():
        raise ValueError("同时发现 opencode.json 和 opencode.jsonc，无法确定应修改哪个文件")
    changes = []
    for path, skill in files:
        entry = entries.get(str(path))
        if disable and skill is not None:
            continue
        if skill is not None:
            # Allow an identical external skill (including a directory junction) as
            # a read-only dependency. Never replace or remove the linked source.
            if entry and entry.get("borrowed") and remove:
                continue
            existing_skill = read(path)
            if (not entry or entry.get("borrowed")) and existing_skill is not None and (
                    existing_skill.replace(b"\r\n", b"\n") == skill.replace(b"\r\n", b"\n")):
                entries[str(path)] = {"borrowed": True}
                continue
            if entry and entry.get("borrowed"):
                raise ValueError(f"共享 Skill 已变化或缺失，请检查 {path}")
        check_path(path)
        current = read(path)
        initial = decode(entry["original"]) if entry else current
        if skill is None:
            desired = None if disable else registration(name)
            existing, updated = patch(name, current, desired)
            # Only repair absent managed entries on explicit install. Preserve edits.
            if entry and existing != entry["installed"] and not (
                    existing is None and not remove and not disable):
                raise ValueError(f"已登记的插件配置被修改，保留现状 {path}")
            if not entry and existing is not None and existing != desired and not replace:
                raise ValueError(f"已有同名配置 {path}，确认接管时使用 --replace")
            if remove:
                previous, _ = patch(name, initial, None)
                updated = patch(name, current, previous)[1]
            installed = desired
        else:
            if entry and ((current is None and remove) or (
                    current is not None and hashlib.sha256(current).hexdigest() != entry["installed"])):
                raise ValueError(f"Skill 安装后已被修改，保留现状 {path}")
            if not entry and current is not None and current != skill and not replace:
                raise ValueError(f"已有同名 Skill {path}，确认接管时使用 --replace")
            updated = initial if remove else skill
            installed = hashlib.sha256(skill).hexdigest()
        if remove:
            if current is not None and hashlib.sha256(current).hexdigest() == entry["digest"]:
                updated = initial
        else:
            # Keep the first backup across upgrades and unrelated user edits.
            digest = hashlib.sha256(updated or b"").hexdigest()
            if entry and entry["digest"] != hashlib.sha256(current or b"").hexdigest():
                digest = None
            entries[str(path)] = {"original": encode(initial), "installed": installed, "digest": digest}
        if current != updated:
            changes.append((path, current, updated))
    output = None if remove else json.dumps(entries, ensure_ascii=False).encode()
    if saved != output:
        changes.append((record, saved, output))
    return changes


def apply(changes):
    completed = []
    try:
        for path, before, after in changes:
            check_path(path)
            if read(path) != before:
                raise RuntimeError(f"文件在安装期间发生变化 {path}")
            write(path, after)
            completed.append((path, before, after))
    except BaseException:
        failed = []
        for path, before, after in reversed(completed):
            try:
                if read(path) == after:
                    write(path, before)
                else:
                    failed.append(str(path))
            except OSError:
                failed.append(str(path))
        if failed:
            raise RuntimeError("部分文件无法回滚，请检查 " + ", ".join(failed)) from None
        raise


NAMES = {"codex": "Codex", "dsh": "DeepSeek Harness", "opencode": "OpenCode"}
LABELS = {"ready": "配置正常", "update": "需更新", "external": "已有外部配置，未接管",
          "available": "已检测，未安装", "missing": "未检测到", "disabled": "已停用", "error": "检查失败"}


def inventory(user_home=None, target=None):
    files, skills, detected = locations(user_home)
    rows = []
    for name in ([target] if target else CLIENTS):
        config = files[name]
        managed = receipt(name).exists()
        detail = ""
        try:
            existing, _ = patch(name, read(config), registration(name))
            if managed:
                pending = plan(name, config, skills, False, False)
                code = "update" if any(p != receipt(name) for p, _, _ in pending) else "ready"
                if existing is None:
                    code = "disabled"
            elif existing is not None:
                code = "external"
            else:
                code = "available" if name in detected else "missing"
        except (ValueError, OSError, KeyError, TypeError) as exc:
            code = "error"
            detail = str(exc) if isinstance(exc, ValueError) else "无法读取配置或安装记录"
        rows.append(dict(id=name, name=NAMES[name], config=str(config), managed=managed,
                         detected=name in detected, status=code, label=LABELS[code], detail=detail))
    return rows


def report(user_home=None, target=None):
    rows = inventory(user_home, target)
    for row in rows:
        print(row["id"], row["label"], row["config"], row["detail"])
    return all(row["status"] not in ("update", "error") and
               (not target or row["status"] == "ready") for row in rows)


def prepare(names, action, replace=False, user_home=None):
    if (not isinstance(names, list) or not 1 <= len(names) <= len(CLIENTS)
            or any(name not in CLIENTS for name in names) or len(set(names)) != len(names)
            or action not in ("install", "disable", "uninstall")
            or type(replace) is not bool or (replace and action != "install")):
        raise ValueError("请选择有效的客户端与操作")
    files, skills, _ = locations(user_home)
    changes = []
    for name in names:
        changes.extend(plan(name, files[name], skills, action == "uninstall", replace, disable=action == "disable"))
    return changes


def summary(changes):
    return [{"path": str(path), "action": "移除" if after is None else "新建" if before is None else "更新"}
            for path, before, after in changes]


def choose(user_home):
    rows = inventory(user_home)
    print("选择接入客户端，图形界面可使用 agentlink ui")
    for index, row in enumerate(rows, 1):
        print(f"  {index}. {row['name']}  {row['label']}")
    while True:
        line = input("输入编号（多选用空格或逗号分隔，a 选择已检测项，回车取消）> ").strip().lower()
        if line in ("", "q"):
            return []
        if line == "a":
            return [row["id"] for row in rows if row["detected"] or row["managed"]]
        values = line.replace(",", " ").replace("，", " ").split()
        if values and all(v in ("1", "2", "3") for v in values):
            return list(dict.fromkeys(rows[int(v)-1]["id"] for v in values))
        print("请输入列表中的编号")


def run(args):
    if args.command == "integrations":
        return 0 if report(args.user_home, args.target) else 1
    try:
        return run_install(args)
    except (EOFError, KeyboardInterrupt):
        print("已取消")
        return 1


def run_install(args):
    files, _, detected = locations(args.user_home)
    interactive = not args.target and not args.all
    remove = args.command == "uninstall"
    if interactive:
        chosen = choose(args.user_home)
    else:
        chosen = [args.target] if args.target else [
            name for name in CLIENTS if receipt(name).exists() or (not remove and name in detected)]
    if not chosen:
        print("没有匹配的客户端，无需修改")
        return 0
    for name in chosen:
        print(name, files[name])
    replace = getattr(args, "replace", False)

    def preview():
        return prepare(chosen, args.command, replace, args.user_home)

    try:
        changes = preview()
    except ValueError as exc:
        if not interactive or replace or "--replace" not in str(exc):
            raise
        print(exc)
        if input("是否备份并接管所选客户端的同名配置？[y/N] ").strip().lower() != "y":
            return 0
        replace = True
        changes = preview()
    if not changes:
        print("无需修改")
        return 0
    for row in summary(changes):
        print(row["action"], row["path"])
    if args.dry_run:
        print("预览完成，未写入文件")
        return 0
    if interactive and input("确认写入以上文件？[y/N] ").strip().lower() != "y":
        print("已取消")
        return 0
    with exclusive(HOME / "integrations.lock"):
        if preview() != changes:
            raise RuntimeError("配置发生变化，请重新预览")
        apply(changes)
    print("已完成，请重新加载相关客户端并在新回合核对工具")
    return 0
