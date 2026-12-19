"""Bootstrap and inspect a Tree node backed by one existing OpenCode session.

Typical use::

    python -m agentlink.opencode --list-sessions
    python -m agentlink.opencode --opencode-session-id ses_... --label opencode-node

Registration is idempotent: the Tree session id and bearer token are saved under
``data/tree-node-opencode/state.json`` and reused on later runs.  The actual
queue/claim/result loop runs inside the OpenCode server plugin; this CLI only
verifies the OpenCode host, registers the Tree node and writes the local state
file that the plugin reads.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

from .opencode_api import OpenCodeAPIError, OpenCodeClient, discover_service
from agentlink.host.config import HOME, load_env
from agentlink.service import discover_port
from .state import StateStore
from .tree_api import TreeAPIError, TreeClient

LOG = logging.getLogger("tree_node_opencode")
DEFAULT_STATE = HOME / "data" / "tree-node-opencode" / "state.json"
DEFAULT_LABEL = "opencode-node"
DEFAULT_BASE_URL = "http://127.0.0.1:18765"


def _text(value, label, *, required=True, limit=10000):
    if not isinstance(value, str):
        if required:
            raise ValueError(f"{label} 必须是字符串")
        return ""
    value = value.strip()
    if required and not value:
        raise ValueError(f"{label} 不能为空")
    if len(value) > limit:
        raise ValueError(f"{label} 不能超过 {limit} 字符")
    return value


def _loopback(base_url):
    parsed = urlparse(base_url)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("--base-url 必须是本机回环 HTTP 地址")
    if parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("--base-url 只能包含协议、主机和端口")
    return base_url.rstrip("/")


def _model_name(session):
    model = session.get("model") if isinstance(session, dict) else None
    if not isinstance(model, dict):
        return ""
    provider = model.get("providerID") or model.get("provider")
    name = model.get("id") or model.get("model")
    if provider and name:
        return f"{provider}/{name}"
    return str(name or provider or "")


def _workspace(session):
    location = session.get("location") if isinstance(session, dict) else None
    directory = location.get("directory") if isinstance(location, dict) else None
    return str(directory or "")


def _same_path(left, right):
    try:
        return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))
    except OSError:
        return os.path.normcase(str(left)) == os.path.normcase(str(right))


def _public_session(session):
    time = session.get("time") if isinstance(session, dict) else None
    return {
        "session_id": session.get("id"),
        "title": session.get("title"),
        "workspace": _workspace(session),
        "model": _model_name(session),
        "created": (time or {}).get("created"),
        "updated": (time or {}).get("updated"),
        "archived": (time or {}).get("archived"),
    }


def _print_sessions(client, limit):
    sessions = [_public_session(session) for session in client.list_sessions(limit=limit)]
    print(json.dumps(sessions, ensure_ascii=False, indent=2))


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m agentlink.opencode",
        description="把一条已存在的 OpenCode 原会话接入 Tree 子节点。",
    )
    parser.add_argument("--base-url", default=os.getenv("TREE_BASE_URL"))
    parser.add_argument("--label", default=os.getenv("TREE_NODE_LABEL", DEFAULT_LABEL))
    parser.add_argument("--state-file", default=str(DEFAULT_STATE))
    parser.add_argument("--opencode-session-id", default=os.getenv("TREE_OPENCODE_SESSION", ""))
    parser.add_argument("--opencode-url", default=os.getenv("OPENCODE_URL", ""))
    parser.add_argument("--opencode-password", default=os.getenv("OPENCODE_PASSWORD", ""))
    parser.add_argument("--opencode-service-file", default="")
    parser.add_argument("--workspace", default="", help="默认取 OpenCode 原会话的工作目录")
    parser.add_argument("--model-name", default=os.getenv("TREE_NODE_MODEL", ""))
    parser.add_argument("--limit", type=int, default=30, help="--list-sessions 返回条数")
    parser.add_argument("--list-sessions", action="store_true", help="列出可选的 OpenCode 会话")
    parser.add_argument("--print-identity", action="store_true", help="输出 Tree 子节点 ID 和 token")
    parser.add_argument("--check", action="store_true", help="只校验现有身份和原会话，不重新注册")
    return parser


def _connect(args):
    service = discover_service(args.opencode_service_file or None)
    url = args.opencode_url or (service or {}).get("url")
    password = args.opencode_password or (service or {}).get("password")
    if not url or not password:
        raise ValueError("没有找到 OpenCode 本机服务凭据；请用 --opencode-url/--opencode-password 指定")
    client = OpenCodeClient.from_service({"url": url, "password": password,
                                          "pid": (service or {}).get("pid"),
                                          "version": (service or {}).get("version")})
    info = client.info()
    if client.pid and info.get("pid") and int(client.pid) != int(info["pid"]):
        raise RuntimeError(
            f"OpenCode 服务实例已变化：登记 pid={client.pid}，实际 pid={info.get('pid')}。"
            "请重启 OpenCode 后重试，避免写入另一个服务实例。"
        )
    return client, info, service


def _ensure_identity(args, client, store, session):
    workspace = _workspace(session)
    if args.workspace and not _same_path(args.workspace, workspace):
        raise ValueError(f"指定的工作目录 {args.workspace} 与 OpenCode 原会话目录 {workspace} 不一致")
    state = store.load()
    tree = state.get("tree") if isinstance(state.get("tree"), dict) else {}
    registered_native = (state.get("opencode") or {}).get("session_id")
    if registered_native and registered_native != session["id"]:
        raise ValueError("此状态文件已用于另一条 OpenCode 原会话。请从 Tree 面板接入新会话。")
    token = str(tree.get("token") or "")
    label = _text(args.label, "label", limit=100)
    model_name = _text(args.model_name, "model_name", required=False, limit=200) or _model_name(session)
    conversation = {
        "session_id": session["id"],
        "title": _text(session.get("title") or "", "title", required=False, limit=160),
        "workspace": workspace,
    }

    registered = False
    if token and tree.get("session_id"):
        tree_client = TreeClient(args.base_url, token)
        try:
            tree_client.configure_runtime("opencode", model_name, discoverable=True,
                                          conversation=conversation)
        except TreeAPIError as exc:
            if exc.status != 403 or args.check:
                raise
            LOG.warning("保存的 Tree 凭据已失效，将重新注册；已有绑定需要重新建立")
            token = ""
        else:
            return tree_client, {"session_id": tree["session_id"], "token": token, "label": tree.get("label", label)}

    if args.check:
        raise RuntimeError("Tree 子节点尚未注册或凭据已失效")

    tree_client = TreeClient(args.base_url)
    reply = tree_client.register(label)
    token = reply["token"]
    tree_client.token = token
    registered = True
    tree_client.configure_runtime("opencode", model_name, discoverable=True, conversation=conversation)
    return tree_client, {"session_id": reply["session_id"], "token": token, "label": label, "registered": registered}


def main(argv=None):
    load_env()
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if not args.base_url and not args.list_sessions:
            args.base_url = f"http://127.0.0.1:{discover_port()}"
        args.base_url = _loopback(args.base_url or DEFAULT_BASE_URL)
        args.label = _text(args.label, "label", limit=100)
        store = StateStore(args.state_file)
        client, info, service = _connect(args)

        if args.list_sessions:
            _print_sessions(client, max(1, min(args.limit, 200)))
            return 0

        session_id = _text(args.opencode_session_id, "opencode_session_id", limit=160)
        if not session_id.startswith("ses"):
            raise ValueError("--opencode-session-id 必须是 OpenCode 的 ses... 会话 ID")
        try:
            session = client.get_session(session_id)
        except OpenCodeAPIError as exc:
            if exc.status == 404:
                raise ValueError(f"OpenCode 中不存在会话 {session_id}") from exc
            raise
        if not session:
            raise ValueError(f"OpenCode 中不存在会话 {session_id}")
        if not _model_name(session):
            # session.get omits the model; the list endpoint includes it.
            for candidate in client.list_sessions(limit=200):
                if candidate.get("id") == session_id:
                    session = {**session, "model": candidate.get("model")}
                    break
        workspace = _workspace(session)
        if not workspace or not Path(workspace).is_dir():
            raise ValueError(f"OpenCode 原会话的工作目录不存在：{workspace!r}")

        tree_client, tree = _ensure_identity(args, client, store, session)
        state = store.load()
        state["tree"] = {
            "session_id": tree["session_id"],
            "token": tree["token"],
            "label": tree.get("label") or args.label,
            "base_url": args.base_url,
        }
        state["opencode"] = {
            "session_id": session_id,
            "title": session.get("title") or "",
            "workspace": workspace,
            "base_url": client.base_url,
            "model": _model_name(session),
        }
        store.save(state)
    except (ValueError, RuntimeError, OSError, TreeAPIError, OpenCodeAPIError) as exc:
        LOG.error("失败：%s", exc)
        return 1

    if args.print_identity:
        print(json.dumps({
            "session_id": tree["session_id"],
            "token": tree["token"],
            "label": tree.get("label") or args.label,
            "state_file": str(Path(args.state_file).resolve()),
            "opencode_session_id": session_id,
            "workspace": workspace,
        }, ensure_ascii=False, indent=2))
    else:
        print(json.dumps({
            "tree_session_id": tree["session_id"],
            "label": tree.get("label") or args.label,
            "state_file": str(Path(args.state_file).resolve()),
            "opencode_session_id": session_id,
            "opencode_title": session.get("title") or "",
            "workspace": workspace,
            "model": _model_name(session),
            "opencode_url": client.base_url,
            "registered": bool(tree.get("registered")),
        }, ensure_ascii=False, indent=2))
        print("下一步：在项目 opencode.json(c) 中启用 agentlink/opencode/plugin，"
              "重启 OpenCode 或重载该目录，然后在 Tree 面板的「外部 Harness 节点」中绑定。",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
