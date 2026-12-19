import argparse
import json

from agentlink.host.config import load_env
from agentlink.host.model import Model, ModelError
from agentlink.tree.skills import NodeSkill

from . import SESSION_SKILL_NAME, SESSION_SKILL_PATH
from .client import SessionAgent, SessionClient, SessionRequestError
from .credentials import load_credentials
from .runtime import SessionRuntime


def _show(value):
    if isinstance(value, str):
        print(value)
    else:
        print(json.dumps(value, ensure_ascii=False, indent=2))


def _show_tree(tree):
    if tree is None:
        print("该会话尚未加入协作组。")
        return
    names = {member["session_id"]: member["label"] for member in tree["members"]}
    if tree.get("topology") in ("graph", "hybrid"):
        for link in tree["links"]:
            print(f"  {names[link['parent_id']]} → {names[link['child_id']]}")
        print(f"{tree['topology'].title()}，模板 {tree['template']}，版本 {tree['revision']}")
        for edge in tree["edges"]:
            print(f"  {names[edge['source_id']]} ↔ {names[edge['target_id']]}")
        return
    print(f"根节点 {names[tree['root_id']]}，模板 {tree['template']}，版本 {tree['revision']}")
    active = {tree["root_id"]}
    for link in tree["links"]:
        print(f"  {names[link['parent_id']]} → {names[link['child_id']]}")
        active.add(link["child_id"])
    standby = [label for session, label in names.items() if session not in active]
    if standby:
        print("待命节点 " + "、".join(standby))


def _chat(name, port, *, role, discoverable, publish):
    credentials = load_credentials(name, port, create=True)
    client = SessionClient(port, credentials["token"])
    skill = NodeSkill.from_file(SESSION_SKILL_NAME, SESSION_SKILL_PATH)
    agent = SessionAgent(client, Model(), skill, role_prompt=role)
    print(f"{name}: {credentials['session_id']}")
    print("正在登记会话配置…", flush=True)
    try:
        publication = agent.initialize(discoverable=discoverable, publish=publish)
        if publication is not None:
            print(f"已发布能力档案：{publication['profile']['role']}")
        elif publish and agent.model.backend != "demo":
            print("本次未收到能力档案，可继续对话。")
    except (ModelError, SessionRequestError, RuntimeError, OSError, ValueError) as exc:
        print(f"本次档案登记未完成：{exc}")
    print("输入问题开始一轮对话。客户端在后台收件、领取并汇总委托。")
    print("/catalog 查看能力档案，/tree 查看树结构，/inbox 查看新事件，/step 手动推进。")
    print("/graph 查看邻居，/request 邻居名 任务，/mail [已处理序号] 读取并确认消息。")
    print("/delegate 子会话名 任务  |  /clarify 任务ID 补充信息  |  /exit")
    with SessionRuntime(agent, _show):
        _chat_loop(name, port, agent)


def _chat_loop(name, port, agent):
    client = agent.client
    while True:
        try:
            value = input(f"{name}> ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if not value:
            continue
        if value == "/exit":
            return
        try:
            if value == "/inbox":
                _show(agent.inbox())
            elif value == "/catalog":
                _show(client.request("/catalog"))
            elif value == "/tree":
                _show_tree(client.request("/tree"))
            elif value == "/graph":
                _show(client.request("/graph"))
            elif value == "/mail" or value.startswith("/mail "):
                _show(client.request("/graph/messages", {"after": int(value[6:] or 0)}))
            elif value.startswith("/request "):
                _, peer, instruction = value.split(maxsplit=2)
                _show(agent.request_peer(peer, instruction))
            elif value == "/step":
                _show(agent.step())
            elif value.startswith("/delegate "):
                _, child, instruction = value.split(maxsplit=2)
                child_id = load_credentials(child, port)["session_id"]
                _show(client.dispatch("/delegate", {"child_id": child_id, "instruction": instruction}))
            elif value.startswith("/clarify "):
                _, task_id, context = value.split(maxsplit=2)
                _show(client.request("/clarify", {"task_id": task_id, "context": context}))
            elif value.startswith("/"):
                print("未知命令")
            else:
                turn = agent.turn(value)
                answer = turn["answer"]
                if isinstance(answer, dict) and "root_id" in answer and "links" in answer:
                    _show_tree(answer)
                else:
                    _show(answer)
        except (ModelError, SessionRequestError, RuntimeError, OSError, ValueError) as exc:
            print(f"当前操作失败：{exc}")


def _graph_command(args):
    session = load_credentials(args.session, args.port)
    client = SessionClient(args.port, session["token"])
    if args.graph_command == "show":
        _show(client.request("/graph"))
        return
    if args.graph_command == "create":
        members = [load_credentials(name, args.port) for name in args.members]
        manager = load_credentials(args.manager, args.port)["session_id"] if args.manager else None
        _show_tree(client.request("/graph/create", {
            "member_tokens": [member["token"] for member in members],
            "template": args.template, "manager_id": manager,
        }))
        return
    graph = client.request("/graph")
    if args.graph_command == "unlink":
        tokens = [load_credentials(name, args.port)["token"] for name in args.members]
        _show(client.request("/graph/unlink", {
            "member_tokens": tokens, "revision": graph["revision"], "graph_id": graph["graph_id"],
        }))
        return
    edges = [{"source_id": _member_id(graph["members"], source), "target_id": _member_id(graph["members"], target)}
             for source, target in args.edge]
    _show_tree(client.request("/graph", {
        "template": args.template, "revision": graph["revision"], "graph_id": graph["graph_id"], "edges": edges,
    }))


def _member_id(members, value):
    matches = [member["session_id"] for member in members if value in (member["label"], member["session_id"])]
    if len(matches) != 1:
        raise ValueError("请使用组内唯一的名称或会话 ID")
    return matches[0]


def _tree_command(args):
    session = load_credentials(args.session, args.port)
    client = SessionClient(args.port, session["token"])
    if args.tree_command == "create":
        member_tokens = [load_credentials(name, args.port)["token"] for name in args.members]
        _show_tree(client.request("/tree/create", {"member_tokens": member_tokens, "template": args.template}))
        return
    tree = client.request("/tree")
    if args.tree_command == "show":
        _show_tree(tree)
        return
    if tree is None or tree.get("topology") in ("graph", "hybrid") or tree["root_id"] != session["session_id"]:
        raise ValueError("请使用协作组根节点执行此操作")
    members = {}
    for member in tree["members"]:
        members.setdefault(member["label"], []).append(member["session_id"])

    def node_id(name):
        ids = members.get(name, [])
        if len(ids) == 1:
            return ids[0]
        if any(name in choices for choices in members.values()):
            return name
        raise ValueError(f"会话 {name} 不在本组或名称重复，请使用会话 ID")

    if args.tree_command == "move":
        _show_tree(client.request("/tree/move", {
            "child_id": node_id(args.child), "parent_id": node_id(args.parent) if args.parent else "",
            "revision": tree["revision"],
        }))
        return
    links = []
    for edge in args.edge:
        parent, sep, child = edge.partition(":")
        if not sep:
            raise ValueError("每条边的格式为 父节点:子节点")
        links.append({"parent_id": node_id(parent), "child_id": node_id(child)})
    _show_tree(client.request("/tree", {
        "template": args.template, "order": [node_id(name) for name in args.order], "links": links,
        "revision": tree["revision"],
    }))


def main():
    load_env()
    parser = argparse.ArgumentParser(description="本地 agent 会话协作")
    parser.add_argument("--port", type=int)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("register", help="为已有外部会话创建本地协作身份").add_argument("name")
    chat = commands.add_parser("chat")
    chat.add_argument("name")
    chat.add_argument("--role", default="", help="本次启动的角色提示词")
    chat.add_argument("--no-profile", action="store_true", help="跳过模型自我介绍")
    visibility = chat.add_mutually_exclusive_group()
    visibility.add_argument("--private", dest="discoverable", action="store_false")
    visibility.add_argument("--discoverable", dest="discoverable", action="store_true")
    chat.set_defaults(discoverable=None)
    commands.add_parser("catalog").add_argument("name", help="用已有会话凭据查看本地目录")
    graph = commands.add_parser("graph", help="初始化或管理平级协作组")
    graph_commands = graph.add_subparsers(dest="graph_command", required=True)
    create = graph_commands.add_parser("create", help="用本地会话凭据建图")
    create.add_argument("session", help="第一位成员")
    create.add_argument("members", nargs="+")
    create.add_argument("--template", choices=("mesh", "ring"), default="mesh")
    create.add_argument("--manager", help="授权修改连接的成员名，默认不授权会话改图")
    graph_commands.add_parser("show", help="显示直连邻居和任务").add_argument("session")
    unlink = graph_commands.add_parser("unlink", help="用全部成员的本地凭据解除终端创建的协作组")
    unlink.add_argument("session")
    unlink.add_argument("members", nargs="+")
    configure = graph_commands.add_parser("set", help="由指定管理员替换图连接")
    configure.add_argument("session")
    configure.add_argument("template", choices=("mesh", "ring", "custom"))
    configure.add_argument("--edge", nargs=2, action="append", default=[], metavar=("FROM", "TO"))
    tree = commands.add_parser("tree", help="初始化或管理动态 Tree 协作组")
    tree_commands = tree.add_subparsers(dest="tree_command", required=True)
    create = tree_commands.add_parser("create", help="指定根会话与备选成员")
    create.add_argument("session", help="根会话名称")
    create.add_argument("members", nargs="*")
    create.add_argument("--template", choices=("star", "chain"), default="star")
    tree_commands.add_parser("show", help="查看所在协作组").add_argument("session")
    configure = tree_commands.add_parser("set", help="替换整个树结构")
    configure.add_argument("session", help="根会话名称")
    configure.add_argument("template", choices=("star", "chain", "custom"))
    configure.add_argument("--order", nargs="+", default=[])
    configure.add_argument("--edge", action="append", default=[])
    move = tree_commands.add_parser("move", help="移动节点，省略新父节点可摘下叶节点")
    move.add_argument("session", help="根会话名称")
    move.add_argument("child")
    move.add_argument("parent", nargs="?")
    for command in ("bind", "unbind"):
        sub = commands.add_parser(command)
        sub.add_argument("parent")
        sub.add_argument("child")
    args = parser.parse_args()
    try:
        if args.command == "register":
            session = load_credentials(args.name, args.port, create=True)
            _show({key: session[key] for key in ("label", "session_id")})
        elif args.command == "chat":
            _chat(args.name, args.port, role=args.role,
                  discoverable=args.discoverable, publish=not args.no_profile)
        elif args.command == "catalog":
            session = load_credentials(args.name, args.port)
            _show(SessionClient(args.port, session["token"]).request("/catalog"))
        elif args.command == "tree":
            _tree_command(args)
        elif args.command == "graph":
            _graph_command(args)
        else:
            parent = load_credentials(args.parent, args.port)
            child = load_credentials(args.child, args.port)
            client = SessionClient(args.port, parent["token"])
            _show(client.request("/" + args.command, {"child_token": child["token"]}))
    except (ModelError, SessionRequestError, RuntimeError, OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
