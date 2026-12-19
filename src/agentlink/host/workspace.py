"""Cooperative task scheduling. Paths are relative to the executor's workspace."""
import json
import os
from pathlib import PureWindowsPath


def declarations(task, access):
    result = {}
    for field in ("read_files", "write_files"):
        values = task.get(field)
        if values is None:
            continue
        if not isinstance(values, list) or len(values) > 64:
            raise ValueError(f"{field} 必须为最多 64 项的文件列表")
        paths = set()
        for value in values:
            if not isinstance(value, str) or not 1 <= len(value) <= 512:
                raise ValueError(f"{field} 需要非空相对路径，最多 512 字符")
            path = value.replace("\\", "/")
            if (path.startswith("/") or any(c in '<>:"|?*' or ord(c) < 32 for c in path)
                    or any(not p or p.endswith((" ", ".")) or PureWindowsPath(p).is_reserved()
                           for p in path.split("/"))):
                raise ValueError(f"{field} 仅接受工作区内的相对文件路径，不可含通配符或路径跳转")
            paths.add(path)
        if paths:
            result[field] = sorted(paths)
    if access == "read" and "write_files" in result:
        raise ValueError("只读任务不能声明 write_files")
    if access == "write" and result and "write_files" not in result:
        raise ValueError("写任务请列出 write_files，纯只读请设 workspace_access=read")
    return result


def contains(root, path):
    try:
        return os.path.commonpath((root, path)) == root
    except ValueError:
        return False


def resolve_files(root, files):
    if not files:
        return None
    if not root or not os.path.isdir(root):
        raise ValueError("文件声明需要执行节点登记可访问的绝对工作目录")
    paths = {}
    for field, access in (("read_files", "read"), ("write_files", "write")):
        for name in files.get(field, ()):
            path = os.path.normcase(os.path.realpath(os.path.join(root, name)))
            if not contains(root, path) or os.path.isdir(path):
                raise ValueError("声明路径必须指向工作区内的文件")
            try:
                if os.stat(path).st_nlink > 1:
                    raise ValueError("多硬链接文件请使用目录级调度并核对其他别名")
            except FileNotFoundError:
                pass  # A new output file may not exist at dispatch.
            except OSError as exc:
                raise ValueError("无法核实声明文件的状态") from exc
            paths[path] = access
    return {"root": root, "files": files, "paths": paths}


def scope(root, access, plan):
    if plan:
        return plan["paths"]
    return {root: access} if root else {}


def conflicts(requested, holder):
    plan = json.loads(holder["file_plan"]) if holder["file_plan"] else None
    held = scope(holder["claimed_workspace"], holder["workspace_access"], plan)
    # Look up ancestors in either direction, avoiding a cross product of two lists.
    for left, right in ((requested, held), (held, requested)):
        for path, mode in left.items():
            while path:
                other = right.get(path)
                if other and (mode == "write" or other == "write"):
                    return True
                parent = os.path.dirname(path)
                if parent == path:
                    break
                path = parent
    return False
