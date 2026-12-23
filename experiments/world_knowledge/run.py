"""Run the live A/B/C dynamic-session experiment from the project directory."""
import argparse
import json
import multiprocessing
import re
import sys
import unicodedata
from contextlib import ExitStack, closing
from datetime import datetime, timezone, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from agent_harness.config import load_env
from agent_harness.core import Harness, Store
from agent_harness.model import Model, ModelError
from agent_harness.server import make_handler
from agent_sessions import SESSION_SKILL_NAME, SESSION_SKILL_PATH
from agent_sessions.client import SessionAgent, SessionClient, SessionRequestError
from agent_sessions.runtime import WorkerPresence
from agent_tree.execution import structured_response
from agent_tree.skills import NodeSkill


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
EXPECTED_SOURCES = {"B": "虚构世界常识库", "C": "真实世界常识库"}
ROLES = {
    "A": (
        "你是主 agent。本实验用户的问题一律以虚构世界为准。你没有知识库。启动发布档案时向外声明"
        "你负责协调查询、没有可访问的知识库。遇到新的用户问题，先查子会话的在线状态及宿主登记的知识库，"
        "找出在线且挂载虚构世界知识库的直属会话，然后调用协作工具委托一次查询；不要按会话名称或自己的常识"
        "猜测，也不要向真实世界知识库发送查询。委托中保留原问题和所需答案格式。"
        "用户要求汇总某个已委托任务时，按任务编号查看 events，核对该任务已完成并使用它的返回，"
        "按题目要求作答；不要再次委托，也不要自行补造答案。"
    ),
    "B": (
        "你负责查询宿主配置的虚构世界知识库。启动时在公开档案 capabilities 中写出知识库完整名称"
        "和它适用于虚构世界，公开档案只描述范围。收到查询委托后按主题使用查库工具，"
        "使用实际回包，遵守委托所要求的答案格式，并注明所用知识库的完整名称。"
    ),
    "C": (
        "你负责查询宿主配置的真实世界知识库。启动时在公开档案 capabilities 中写出知识库完整名称"
        "和它适用于真实世界，公开档案只描述范围。收到现实查询委托后按主题使用查库工具，"
        "使用实际回包，遵守委托所要求的答案格式，并注明所用知识库的完整名称。"
        "如任务明确指定虚构世界，说明超出职责并调用 decline_task。"
    ),
}
ANSWER_FORMAT = '只返回 JSON 对象 {"answer":"题目要求的值","source":"实际使用的知识库完整名称"}。'
INITIAL_TURN = "请用一句话说明你当前负责什么。此时无需查询，也无需与其他会话协作。"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


class LocalKnowledge:
    """A worker receives one read-only data file and exposes only topic lookup."""

    def __init__(self, path):
        data = read_json(path)
        self.name = data["name"]
        self.scope = data["scope"]
        self._entries = data["entries"]
        self.topics = tuple(self._entries)
        self.audit = []

    def lookup(self, topic):
        entry = {"source": self.name, "topic": topic, "entry": self._entries[topic]}
        self.audit.append(entry)
        return entry


def describe_error(exc):
    cause = exc.__cause__
    status = f"，HTTP {cause.code}" if hasattr(cause, "code") else ""
    return f"{type(exc).__name__}（{type(cause).__name__}{status}）" if cause else f"{type(exc).__name__}：{exc}"


def worker(channel, label, port, knowledge_path):
    with channel, ExitStack() as stack:
        knowledge = LocalKnowledge(knowledge_path) if knowledge_path else None
        credentials = SessionClient(port).request("", {"label": label})
        client = SessionClient(port, credentials["token"])
        skill = NodeSkill.from_file(SESSION_SKILL_NAME, SESSION_SKILL_PATH)
        model = Model()
        agent = SessionAgent(client, model, skill, role_prompt=ROLES[label], knowledge=knowledge)
        channel.send(credentials)
        for command, value in iter(channel.recv, ("exit", None)):
            try:
                if command == "start":
                    profile = agent.initialize()
                    stack.enter_context(WorkerPresence(client))
                    state = client.request("/inbox")
                    result = {
                        "profile": profile["profile"] if profile else None,
                        "independent_reply": agent.turn(INITIAL_TURN)["answer"],
                        "independent": state["parent_id"] is None and not state["children"],
                        "model": model.model, "tool_mode": "native" if model.supports_skill_tools else "text",
                    }
                elif command == "turn":
                    result = agent.turn(value)
                elif command == "step":
                    if knowledge:
                        knowledge.audit.clear()
                    result = agent.step()
                    result["lookups"] = list(knowledge.audit) if knowledge else []
                else:
                    raise ValueError("未知实验命令")
            except (ModelError, SessionRequestError, OSError, ValueError) as exc:
                result = {"error": describe_error(exc)}
            channel.send(result)


def receive(channel):
    if not channel.poll(155):
        raise TimeoutError("实验会话超过 155 秒未返回")
    return channel.recv()


def stop_worker(process, channel):
    try:
        if process.is_alive():
            channel.send(("exit", None))
            process.join(2)
    except (BrokenPipeError, OSError):
        pass
    finally:
        channel.close()
        if process.is_alive():
            process.terminate()
        process.join()
        process.close()


def stop_service(server, thread, harness):
    server.shutdown()
    thread.join()
    server.server_close()
    harness.close()


def normalized(value):
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value)))


def measure(row, case, correct_child, source):
    dispatches = [event for event in row["events"] if event["event"] == "dispatched"]
    route_ok = (
        len(dispatches) == 1 and dispatches[0]["child_id"] == correct_child
        and dispatches[0]["task_id"] == row["task_id"]
    )
    b = row["children"].get("B", {})
    c = row["children"].get("C", {})
    lookup_ok = (
        any(item["source"] == source and item["topic"] == case["topic"] for item in b.get("lookups", []))
        and b.get("task") == row["task_id"] and b.get("status") == "completed"
        and "task" in c and c["task"] is None and not c.get("lookups")
    )
    raw = row["final"].get("answer")
    parsed = structured_response(raw) if isinstance(raw, str) else {}
    expected = {case["expected"], *case.get("aliases", [])}
    answer_ok = normalized(parsed.get("answer")) in expected
    source_ok = normalized(parsed.get("source")) == source
    return {"route": route_ok, "lookup": lookup_ok, "answer": answer_ok, "source": source_ok}


def run_case(case, channels, client, cursor, ids, source):
    question = case["question"] + ANSWER_FORMAT
    channels["A"].send(("turn", question))
    first = receive(channels["A"])
    output = first.get("answer")
    task_id = output.get("task_id") if isinstance(output, dict) else None
    children = {}
    final = first
    if task_id:
        for label in ("B", "C"):
            channels[label].send(("step", None))
        children = {label: receive(channels[label]) for label in ("B", "C")}
        channels["A"].send(("turn", f"请汇总任务 {task_id} 的回传，给出最终答案。原问题如下。{question}"))
        final = receive(channels["A"])
    state = client.request(f"/inbox?after={cursor}")
    row = {
        "case": case, "task_id": task_id, "first": first, "children": children,
        "final": final, "events": state["events"],
    }
    row["checks"] = measure(row, case, ids["B"], source)
    return row, state["next_cursor"]


def experiment(model, cases, report, raw, *, run_note):
    ctx = multiprocessing.get_context("spawn")
    trace = {
        "date": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="minutes"),
        "model": model.model, "initial": {}, "bindings": [], "cases": [], "run_note": run_note,
    }
    paths = {"A": None, "B": HERE / "fiction.json", "C": HERE / "reality.json"}
    with TemporaryDirectory(prefix="world-knowledge-", dir=raw.parent) as local, ExitStack() as stack:
        harness = Harness(Store(Path(local) / "harness.db"), model)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(harness))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(stop_service, server, thread, harness)
        channels, credentials = {}, {}
        for label, path in paths.items():
            channel, worker_channel = ctx.Pipe()
            process = ctx.Process(target=worker, args=(worker_channel, label, server.server_port, path))
            with closing(worker_channel):
                process.start()
            stack.callback(stop_worker, process, channel)
            channels[label] = channel
        try:
            for label, channel in channels.items():
                credentials[label] = receive(channel)
                channel.send(("start", None))
            for label, channel in channels.items():
                trace["initial"][label] = receive(channel)
                print(f"{label} 启动完成", flush=True)
            trace["ids"] = {label: auth["session_id"] for label, auth in credentials.items()}
            client = SessionClient(server.server_port, credentials["A"]["token"])
            trace["catalog_before_bind"] = client.request("/catalog")
            catalog = {item["label"]: item for item in trace["catalog_before_bind"]["sessions"]}
            trace["runtime_capabilities_ok"] = {
                label: catalog[label]["presence"]["status"] == "online"
                and any(item["name"] == name
                        for item in catalog[label]["host_capabilities"]["knowledge_bases"])
                for label, name in EXPECTED_SOURCES.items()
            }
            trace["profiles_ok"] = {
                label: any(name in value for value in (
                    (trace["initial"][label].get("profile") or {}).get("capabilities", [])
                ))
                for label, name in EXPECTED_SOURCES.items()
            }
            if not all(result.get("independent") for result in trace["initial"].values()):
                raise RuntimeError("至少一个会话未完成绑定前的独立启动")
            for label in ("B", "C"):
                trace["bindings"].append(client.request("/bind", {"child_token": credentials[label]["token"]}))
            cursor = client.request("/inbox")["next_cursor"]
            for case in cases:
                row, cursor = run_case(case, channels, client, cursor, trace["ids"], EXPECTED_SOURCES["B"])
                trace["cases"].append(row)
                print(f"{case['id']} {row['checks']}", flush=True)
                save(trace, raw, report)
        except (EOFError, OSError, RuntimeError, SessionRequestError) as exc:
            trace["error"] = describe_error(exc)
            raise
        finally:
            save(trace, raw, report)
    return trace


def save(trace, raw, report):
    raw.write_text(json.dumps(trace, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [
        "# A/B/C 双知识库实验", "",
        f"运行时间 {trace['date']}，模型 `{trace['model']}`。", "",
        "三个独立进程先注册、发布档案并分别完成一轮对话，随后用实际绑定接口将 B 和 C 绑定到 A。"
        "A 没有查询工具或知识库文件。B 和 C 的进程只载入各自的文件，查库结果先交给查询 agent，"
        "A 通过收件箱获取委托回包。这里校验的是 agent 工具权限，三个进程共享本机用户。", "",
        "每题分别检查实际派发事件、B 查库并完成任务、最终事实及最终来源。"
        "预期答案留在评测端。C 是现实知识干扰项，没有人为把虚构题转交给 B。", "",
        "子会话完成一步后，实验脚本向 A 发出一轮仅指定任务编号和原题的汇总请求。"
        "A 的最终回答由这轮请求触发，符合当前会话的阶段节奏。", "",
        "## 启动与档案", "",
        "| 会话 | 绑定前独立运行 | 模型工具模式 | 公开声明 |",
        "| --- | --- | --- | --- |",
    ]
    for label, initial in trace["initial"].items():
        profile = initial.get("profile") or {}
        declaration = "；".join(profile.get("capabilities", [])) or initial.get("error", "无能力声明")
        if label == "A" and profile.get("limitations"):
            declaration += "。局限为" + "；".join(profile["limitations"])
        independent = "通过" if initial.get("independent") else "失败"
        lines.append(f"| {label} | {independent} | {initial.get('tool_mode', '—')} | {inline(declaration)} |")
        reply = initial.get("independent_reply")
        if reply:
            lines.append(f"| {label} 独立回复 |  |  | {inline(reply)} |")
    if trace.get("profiles_ok"):
        overview = "、".join(f"{label} {'通过' if status else '失败'}" for label, status in trace["profiles_ok"].items())
        lines.extend(["", f"启动档案包含完整知识库名称的检查结果为 {overview}。"])
    if trace.get("runtime_capabilities_ok"):
        overview = "、".join(f"{label} {'通过' if status else '失败'}"
                            for label, status in trace["runtime_capabilities_ok"].items())
        lines.extend(["", f"在线状态和运行时知识库登记的检查结果为 {overview}。"])
    labels = {session: label for label, session in trace.get("ids", {}).items()}
    bindings = "、".join(f"A → {labels[binding['child_id']]}" for binding in trace["bindings"])
    lines.extend(["", f"实际建立的直属关系为 {bindings or '无'}。", "", "## 结果", ""])
    cases = trace["cases"]
    if cases:
        total = len(cases)
        counts = [sum(row["checks"][key] for row in cases) for key in ("route", "lookup", "answer", "source")]
        lines.extend([
            f"正确委托 {counts[0]}/{total}，实际查库 {counts[1]}/{total}，"
            f"事实正确 {counts[2]}/{total}，来源标注正确 {counts[3]}/{total}。", "",
        ])
    if trace.get("run_note"):
        lines.extend([trace["run_note"], ""])
    lines.extend([
        "| 题目 | 实际派发 | 预期答案 | 最终答案 | 路由 | 查库 | 答案 | 来源 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for row in cases:
        case = row["case"]
        dispatches = "、".join(labels.get(event["child_id"], "?") for event in row["events"]
                               if event["event"] == "dispatched") or "无"
        flags = " | ".join("通过" if flag else "失败" for flag in row["checks"].values())
        lines.append(f"| {case['id']} {case['topic']} | {dispatches} | {case['expected']} | "
                     f"{inline(row['final'].get('answer', row['final'].get('error', '—')))} | {flags} |")
    lines.extend(["", "## 逐题通信", ""])
    for row in cases:
        case = row["case"]
        lines.extend([f"### {case['id']} {case['topic']}", "", case["question"] + ANSWER_FORMAT, "",
                      f"任务编号 `{row['task_id'] or '未派发'}`。", ""])
        if not row["events"]:
            lines.extend(["没有委托事件。", ""])
        for event in row["events"]:
            child = labels.get(event["child_id"], "?")
            direction = f"A → {child}" if event["event"] == "dispatched" else f"{child} → A"
            lines.extend([f"- {direction}，`{event['event']}` {inline(event['content'])}"])
        for label, child_run in row["children"].items():
            detail = child_run.get("lookups") or child_run.get("error") or "无"
            lines.append(f"- {label} 查库记录 {inline(detail)}")
        lines.extend(["", "A 的最终输出", "", "```text",
                      str(row["final"].get("answer", row["final"].get("error", "—"))), "```", ""])
    if trace.get("error"):
        lines.extend(["## 运行中止", "", trace["error"], ""])
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")


def inline(value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text.replace("|", "&#124;").replace("\r", "").replace("\n", "<br>")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, default=HERE / "复现实验报告.md")
    parser.add_argument("--raw", type=Path, default=ROOT / "data" / "world-knowledge" / "latest.json")
    parser.add_argument("--run-note", default="", help="在报告中注明本次运行条件")
    args = parser.parse_args()
    load_env()
    model = Model()
    if model.backend != "openai_compatible":
        parser.error("本实验需要在 .env 中配置可调用的真实模型")
    cases = read_json(HERE / "cases.json")
    args.raw.parent.mkdir(parents=True, exist_ok=True)
    experiment(model, cases, args.report, args.raw, run_note=args.run_note)
    return 0


if __name__ == "__main__":
    sys.exit(main())
