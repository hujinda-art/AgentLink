import json
from dataclasses import dataclass, field
from threading import Event, Lock
from time import monotonic, time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from agent_harness.model import ModelError
from agent_harness.session_protocol import request_limit
from agent_harness.sessions import FOLLOWUP_EVENTS
from agent_tree.execution import StageBudget, call_model, current_stage, structured_response
from agent_tree.skills import NodeSkill

from . import GRAPH_SKILL_NAME, GRAPH_SKILL_PATH, HYBRID_SKILL_NAME, HYBRID_SKILL_PATH


class SessionRequestError(Exception):
    def __init__(self, status, message, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload


class SessionTopologyChanged(SessionRequestError):
    pass


class DispatchOutcomeUnknown(OSError):
    def __init__(self, request_id):
        super().__init__(f"派发结果未知。重试时请保留原参数和 request_id {request_id}。")
        self.request_id = request_id


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SessionClient:
    def __init__(self, port=8000, token=""):
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("port 必须在 1–65535 之间")
        self._origin = f"http://127.0.0.1:{port}"
        self._token = token
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def request(self, endpoint, data=None, *, timeout=10):
        return self._request_json("/sessions" + endpoint, data, timeout, self._token)

    def dispatch(self, endpoint, data):
        request_id = data.get("request_id")
        key = uuid4().hex if request_id is None else request_id
        payload = {**data, "request_id": key}
        for attempt in range(3):
            try:
                return self.request(endpoint, payload)
            except SessionRequestError as exc:
                if exc.status < 500 and exc.status not in (408, 429):
                    raise
                error = exc
            except (OSError, ValueError) as exc:
                error = exc
            if attempt == 2:
                raise DispatchOutcomeUnknown(key) from error

    def request_harness(self, endpoint, data=None, *, timeout=10):
        return self._request_json(endpoint, data, timeout, "")

    def _request_json(self, endpoint, data, timeout, token):
        body = None if data is None else json.dumps(data, ensure_ascii=False).encode()
        limit = request_limit(endpoint)
        if body and len(body) > limit:
            raise SessionRequestError(413, f"请求为 {len(body)} 字节，超过 {limit} 字节上限，未发送。请精简内容。")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        request = Request(self._origin + endpoint, data=body, headers=headers)
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            with exc:
                try:
                    payload = json.load(exc)
                except ValueError:
                    payload = None
            message = payload.get("error") if isinstance(payload, dict) else None
            if exc.code == 409 and isinstance(payload, dict) and payload.get("code") == "topology_changed":
                raise SessionTopologyChanged(exc.code, message, payload) from exc
            raise SessionRequestError(exc.code, message or f"HTTP {exc.code}", payload) from exc


def _tool(name, description, properties):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object", "properties": properties,
                "required": list(properties), "additionalProperties": False,
            },
        },
    }


_FILES = {"type": "array", "maxItems": 64, "items": {"type": "string", "maxLength": 512},
          "description": "相对执行节点工作目录的文件清单，省略读写清单时保护整个目录"}


def _probe_tools(children, graph):
    if not graph:
        targets = [child["child_id"] for child in children
                   if child.get("presence", {}).get("reason") == "usage_limit_exceeded"]
    elif graph.get("topology") == "hybrid":
        nodes = graph["members"] if graph.get("can_manage_graph") else graph["children"]
        targets = [node["session_id"] for node in nodes if node["session_id"] != graph["session_id"]]
    else:
        targets = []
    if not targets:
        return []
    return [_tool("request_recovery_probe", "请求额度恢复探测，遵守宿主退避时间，不重复派发。", {
        "session_id": {"type": "string", "enum": targets},
    })]


_DELIVERY = {"type":"string","enum":["private","inherit_on_takeover","share_upstream"]}
_DISPATCH = {"type":"string","enum":["atomic","best_effort","wait_available"]}


def _delegation_tools(children, *, nested=False):
    children = [child for child in children if child.get("can_delegate", True) and child.get("presence", {}).get("status") != "offline"]
    if not children:
        return []
    task = {
        "child_id": {"type": "string", "enum": [child["child_id"] for child in children]},
        "instruction": {"type": "string"}, "context": {"type": "string"},
    }
    tools = [_tool("delegate", "向一个直属子会话委托一项任务", task)]
    task.update(read_files=_FILES, write_files=_FILES)
    tools[0]["function"]["parameters"]["properties"]["workspace_access"] = {
        "type": "string", "enum": ["read", "write"], "description": "纯只读用 read，默认写入独占",
    }
    tools[0]["function"]["parameters"]["properties"]["stage_timeout_seconds"] = {
        "type": "integer", "minimum": 1, "description": "可按工作量指定每阶段预算，受宿主总时限约束",
    }
    tools[0]["function"]["parameters"]["properties"]["task_timeout_seconds"] = {
        "type": "integer", "minimum": 1, "description": "可按工作量指定从派发起的总预算，受上级和宿主上限约束",
    }
    tools[0]["function"]["parameters"]["properties"]["delivery_policy"] = _DELIVERY
    if len(children) > 1:
        item = dict(tools[0]["function"]["parameters"])
        tools.append(_tool("delegate_many", "同一问题有多项可并行工作时，一次委托给不同直属子会话；宿主汇集结果", {
            "tasks": {"type": "array", "items": item, "minItems": 2, "maxItems": len(children)},
        }))
        tools[-1]["function"]["parameters"]["properties"]["dispatch_policy"] = _DISPATCH
    if nested:
        for tool in tools:
            params = tool["function"]["parameters"]
            params["properties"] = params["properties"] | {
                "background": {"type": "boolean", "description": "设为 true 时派发后继续本阶段"},
            }
    return tools


_GRAPH_ACTIONS = {"request_collaboration", "send_peer_message", "broadcast_message",
                  "read_graph_messages", "configure_graph"}


_BOARD_ACTIONS = {f"board_{operation}": "/board/" + operation.replace("_", "-") for operation in (
    "overview", "search", "retrieve", "read", "publish", "revise", "request_room", "review_room",
    "request_change", "review_change", "exchange", "request_help", "respond_help", "close_help",
    "review_publication", "declare", "subscribe", "schedule")}
_BOARD_ACTIONS["get_collaboration_context"] = "/collaboration-context"
_BOARD_ACTIONS["dispatch_task"] = "/dispatch-task"


def _board_tools(board):
    if not board or board.get("mode") != "strict":
        return []
    text = {"type": "string"}
    positive = {"type": "integer", "minimum": 1}
    current = {"run_id": {"type": "string", "enum": [board["run_id"]]}}
    tools = [_tool("board_overview", "查看本轮权限、讨论区和审批队列", {})]

    def add(action, description, required, **optional):
        tool = _tool("board_" + action, description, current | required)
        tool["function"]["parameters"]["properties"].update(optional)
        tools.append(tool)

    add("search", "查询黑板摘要。public 下 expert 查专家，dependencies 传任务 ID 查依赖。仅在同一轮同一查询中使用 next_after", {},
        section=text, scope=text, target_id=text, query=text, unread_only={"type": "boolean"},
        after={"type": "integer", "minimum": 0})
    add("retrieve","查读最新知识或按 entry_id 和 known_version 验证缓存",{},scope=text,section=text,
        target_id=text,query=text,max_results={"type":"integer","minimum":1,"maximum":5},
        entry_id=text,known_version=positive)
    add("read", "读取获准条目，历史版本可传 version", {"entry_id": text}, version=positive)
    add("publish", "按名单发布。跨节点问题在获准讨论区交流，公告只能提交提案", {
        "title": text, "body": text,
        "scope": {"type": "string", "enum": ["task", "private", "direct", "room", "region", "regional_council", "council", "proposal"]},
        "section": {"type": "string", "enum": ["exchange", "knowledge", "issue", "decision", "deliverable", "expert"]},
    }, privacy={"type":"integer","minimum":0,"maximum":2}, target_id=text, request_id=text, wake={"type":"string","enum":["none","request","urgent"]},
        requires_reply={"type":"boolean"}, wake_targets={"type":"array","items":text},conversation_id=text)
    add("revise", "修订自己的非通信、非公告条目", {
        "title": text, "body": text, "entry_id": text, "expected_version": positive})
    add("request_room", "申请临时 L2 讨论区，不授予委派权限", {
        "members": {"type": "array", "minItems": 1, "maxItems": 32, "items": text}, "purpose": text,
    }, ttl_seconds=positive, privacy={"type":"integer","minimum":0,"maximum":2}, request_id=text)
    add("exchange", "独立处理信息询问先 begin，原路回复后 finish", {
        "entry_id": text, "action": {"type": "string", "enum": ["begin", "finish"]}})
    add("request_change", "申请本人同目标的连接或委派权限，或申请本人加入决策区", {
        "target_id": text, "purpose": text, "kind": {"type": "string",
        "enum": ["add_peer", "add_child", "remove", "exchange", "read", "write", "join_council","wake","mute"]}}, request_id=text)
    tools.append(_tool("get_collaboration_context","查看身份、任务和授权范围",{}))
    routed = _tool("dispatch_task", "通过当前 revision、graph_id 按 target_id 正式委派，默认只读。", {
        "revision": {"type":"integer","minimum":0},
        "tasks": {"type":"array","minItems":1,"maxItems":31,"items":{
            "type":"object","required":["target_id","instruction"],"additionalProperties":False,
            "properties":{"target_id":text,"binding_id":text,"instruction":text,"context":text,
                          "workspace_access":{"type":"string","enum":["read","write"]},
                          "read_files":_FILES,"write_files":_FILES,"delivery_policy":_DELIVERY,
                          "stage_timeout_seconds":positive,"task_timeout_seconds":positive}}}})
    routed["function"]["parameters"]["properties"].update(
        graph_id=text, request_id=text, dispatch_policy=_DISPATCH)
    tools.append(routed)
    flags=board.get("options",{})
    tags={"type":"array","items":text,"maxItems":8}
    add("declare","声明能力、知识和最近任务的脱敏标签",{},capabilities=tags,knowledge=tags,recent_work=tags,source_entry=text)
    add("subscribe","按标签订阅求助",{"tags":tags})
    if flags.get("help"):
        add("request_help","发布脱敏匿名问题",{"title":text,"body":text,"section":text,"tags":tags},request_id=text,required_role=text)
        add("respond_help","申请 L2、匿名回答公开问题或反馈",{"entry_id":text},request_id=text,ttl_seconds=positive,
            action={"type":"string","enum":["room","answer","busy","insufficient","unauthorized","declined"]},answer=text,source_entry=text)
        add("close_help","关闭本人求助",{"entry_id":text})
    if flags.get("routing"):
        add("schedule","为本人区域问题匹配只读执行者",{"entry_id":text,"expected_version":positive,"tags":tags,"instruction":text})
    if flags.get("moderation") and board["can_review_rooms"]:
        add("review_publication","查看或审核提案",{"entry_id":text,
            "action":{"type":"string","enum":["inspect","approve","deny","withdraw"]}},title=text,body=text)
    if board["can_review_rooms"]:
        add("review_change", "独立审批连接与委派权限", {"change_id": text,
            "action": {"type": "string", "enum": ["approve", "deny"]}})
        add("review_room", "审核本人未参与的 L2 讨论区，先读概览中的审核要求", {
            "room_id": text, "action": {"type": "string", "enum": ["approve", "deny", "revoke"]}})
    return tools


def _graph_tools(graph, *, nested=False):
    peers = [peer["session_id"] for peer in graph["peers"] if peer.get("can_delegate", True)]
    peer = {"type": "string", "enum": peers}
    text = {"type": "string"}
    seconds = {"type": "integer", "minimum": 1}
    item = {"type": "object", "additionalProperties": False, "required": ["peer_id", "instruction"],
            "properties": {"peer_id": peer, "instruction": text, "context": text,
                           "workspace_access": {"type": "string", "enum": ["read", "write"]},
                           "read_files": _FILES, "write_files": _FILES,
                           "stage_timeout_seconds": seconds, "task_timeout_seconds": seconds}}
    tools = [_tool("read_graph_messages", "读取收件箱。处理后传 next_after 确认，首次传 0。", {
        "after": {"type": "integer", "minimum": 0},
    })]
    if peers:
        item["properties"]["delivery_policy"] = _DELIVERY
        tools.append(_tool("request_collaboration", "向不同直连邻居并发请求协作，派发后可继续工作。", {
            "tasks": {"type": "array", "items": item, "minItems": 1, "maxItems": len(peers)},
        }))
        tools[-1]["function"]["parameters"]["properties"]["dispatch_policy"] = _DISPATCH
    recipients = [peer["session_id"] for peer in graph["peers"]] + graph.get("message_only", [])
    if recipients:
        for name, desc, fields in (
            ("send_peer_message", "向一位直连邻居投递消息", {"peer_id": {"type": "string", "enum": recipients}, "text": text}),
            ("broadcast_message", "向所有直连邻居投递一次消息", {"text": text}),
        ):
            if name == "broadcast_message" and graph.get("board"):
                continue
            tool = _tool(name, desc, fields)
            tool["function"]["parameters"]["properties"]["topic_id"] = text
            tools.append(tool)
    if graph["can_manage_graph"] and not nested:
        member = {"type": "string", "enum": [entry["session_id"] for entry in graph["members"]]}
        edge = {"type": "object", "properties": {"source_id": member, "target_id": member},
                "required": ["source_id", "target_id"], "additionalProperties": False}
        if graph.get("topology") == "hybrid":
            link = {"type": "object", "properties": {"parent_id": member, "child_id": member},
                    "required": ["parent_id", "child_id"], "additionalProperties": False}
            tools.append(_tool("configure_graph", "按用户要求修改混合图，提交全部层级边与平级边。", {
                "template": {"type": "string", "enum": ["custom"]},
                "edges": {"type": "array", "items": edge}, "links": {"type": "array", "items": link},
            }))
            return tools
        tools.append(_tool("configure_graph", "仅用户要求改图时调用。custom 提交全部双向边，其他模板留空数组。", {
            "template": {"type": "string", "enum": ["mesh", "ring", "custom"]},
            "edges": {"type": "array", "items": edge, "maxItems": 496},
        }))
    return tools


def _tree_tools(tree):
    member_ids = [member["session_id"] for member in tree["members"]]
    member = {"type": "string", "enum": member_ids}
    children = [session for session in member_ids if session != tree["root_id"]]
    child = {"type": "string", "enum": children}
    link = {"type": "object", "properties": {"parent_id": member, "child_id": child if children else member},
            "required": ["parent_id", "child_id"], "additionalProperties": False}
    tools = [
        _tool("configure_tree", "只在用户要求切换模板或设置整棵树时调用", {
            "template": {"type": "string", "enum": ["star", "chain", "custom"]},
            "order": {"type": "array", "items": member, "maxItems": len(member_ids),
                      "description": "从根节点开始。star 可留空沿用当前成员，chain 须给出顺序，custom 留空"},
            "links": {"type": "array", "items": link, "maxItems": len(member_ids) - 1,
                      "description": "custom 提供完整的父子关系，star 和 chain 留空"},
        }),
    ]
    if children:
        tools.append(_tool("move_tree_node", "只在用户明确要求移动一个节点、接入组内待命节点或摘下叶节点时调用", {
            "child_id": child,
            "parent_id": {"type": "string", "enum": ["", *member_ids], "description": "新的上级；空字符串摘下叶节点"},
        }))
    return tools


def _matches_schema(value, schema):
    kind = schema["type"]
    if kind == "object":
        fields = schema["properties"]
        return isinstance(value, dict) and set(schema.get("required", fields)) <= value.keys() <= fields.keys() and all(
            _matches_schema(field, fields[key]) for key, field in value.items()
        )
    if kind == "array":
        return isinstance(value, list) and schema.get("minItems", 0) <= len(value) <= schema["maxItems"] and all(
            _matches_schema(item, schema["items"]) for item in value
        )
    if kind == "integer":
        return type(value) is int and value >= schema.get("minimum", value)
    if kind == "boolean":
        return type(value) is bool
    return isinstance(value, str) and ("enum" not in schema or value in schema["enum"])


def _extension_decision_tool(task_ids):
    return _tool("decide_time_extension", "根据加时原因和工作量批准或拒绝。approved_seconds 为 0 表示拒绝。", {
        "task_id": {"type": "string", "enum": task_ids},
        "approved_seconds": {"type": "integer", "minimum": 0},
        "total_extension_seconds": {"type": "integer", "minimum": 0},
    })


@dataclass
class PendingBatch:
    question: str
    tasks: dict
    results: dict = field(default_factory=dict)


class SessionAgent:
    """Read and claim messages at model-call boundaries in this client."""

    def __init__(self, client, model, skill: NodeSkill, *, role_prompt="", knowledge=None):
        self.client = client
        self.model = model
        self._skill = skill
        self._tree_skill = skill
        self._graph_skill = None
        self._role_prompt = role_prompt.strip()
        self._knowledge = knowledge
        self.history = []
        self._recent_events = []
        self._cursor = 0
        self._stage_lock = Lock()
        self._pending_turns = {}
        self._pending_batches = {}
        self._outgoing_result = None

    def _remember(self, entry):
        self.history.append(entry)
        del self.history[:-12]

    def _snapshot(self):
        snapshot = self.client.request(f"/inbox?after={self._cursor}")
        self._cursor = snapshot["next_cursor"]
        self._recent_events = (self._recent_events + snapshot["events"])[-12:]
        return snapshot

    def inbox(self):
        with self._stage_lock:
            return self._snapshot()

    def initialize(self, *, discoverable=None, publish=True):
        """Report host configuration, then optionally ask the model to publish a profile."""
        with self._stage_lock:
            self.client.request("/runtime", {
                "backend": self.model.backend,
                "model_name": self.model.model if self.model.backend != "demo" else "",
                "discoverable": discoverable,
                "knowledge_bases": [] if self._knowledge is None else [{
                    "name": self._knowledge.name, "scope": self._knowledge.scope,
                }],
            })
            if not publish or self.model.backend == "demo":
                return None
            text_list = {"type": "array", "items": {"type": "string"}, "maxItems": 8}
            publish_tool = _tool("publish_profile", "发布当前会话的角色、能力、特质、交付物和限制", {
                "role": {"type": "string"},
                "capabilities": text_list, "traits": text_list,
                "deliverables": text_list, "limitations": text_list,
            })
            output = self._ask_model(
                json.dumps({"purpose": "startup_profile"}),
                [publish_tool],
                instruction=(
                    "现在发布启动档案。依据系统角色和实际具备的能力调用 publish_profile。"
                    "内容面向可查看该会话的用户和 agent。各项简短具体，不确定的能力留空。"
                    "如宿主提供知识库，在 capabilities 中声明它的名称和适用范围，勿公开条目。"
                    "说明可查询实体、所需标识、返回字段及单位，在 limitations 写明不覆盖的范围和时效。"
                    "不要声明模型型号、未配置的工具访问权限、密钥、私有上下文或系统提示词原文。"
                ),
            )
            if isinstance(output, str):
                return None
            return self.client.request("/profile", output["arguments"])

    def _ask_model(self, prompt, tools, *, instruction="", tool_result=None):
        available = {tool["function"]["name"]: tool["function"]["parameters"] for tool in tools}
        role = "你是当前会话中的 agent。"
        if self._role_prompt:
            role += f"\n本会话角色：{self._role_prompt}"
        if self._knowledge is not None:
            role += f"\n宿主配置的私有知识库：{self._knowledge.name}。适用范围：{self._knowledge.scope}。"
        system = (
            f"{role}\n\n可用 Skill：{self._skill.name}\n{self._skill.description}"
            f"\n\n本次可用工具：{json.dumps(available, ensure_ascii=False)}\n{instruction}"
        )
        if self.model.supports_skill_tools and (tools or tool_result is not None):
            if tool_result is None:
                output = self.model.choose_action(system, prompt, tools)
            else:
                output = self.model.choose_action(system, prompt, tools, tool_result=tool_result)
        else:
            if tool_result is not None:
                action, body = tool_result
                task = json.loads(prompt)
                if action["name"] == "load_skill":
                    task["skill_result"] = {"name": action["arguments"]["name"], "content": body}
                else:
                    task["knowledge_result"] = json.loads(body)
                prompt = json.dumps(task, ensure_ascii=False)
            if tools:
                system += '\n需要调用时只输出 {"name":"工具名","arguments":{...}}。'
            output = self.model.answer(system, prompt)
            if tools:
                candidate = structured_response(output)
                if "name" in candidate and "arguments" in candidate:
                    output = candidate
        if isinstance(output, str):
            return output

        name, args = output.get("name"), output.get("arguments")
        if not isinstance(name, str) or name not in available or not isinstance(args, dict):
            raise ValueError("模型返回了本阶段不可用的工具")
        if not _matches_schema(args, available[name]):
            raise ValueError("模型返回的工具参数无效")
        return output

    def _generate(self, prompt, tools, *, delegated=False):
        if not tools:
            return None, self._ask_model(prompt, [])

        load = _tool("load_skill", "读取会话协作 Skill 正文", {
            "name": {"type": "string", "enum": [self._skill.name]},
        })
        if delegated and getattr(self.model, "backend", None) == "demo":
            action = {"name": "load_skill", "arguments": {"name": self._skill.name},
                      "tool_call_id": "demo-load"}
        else:
            instruction = (
                "你已领取一项委托，先调用 load_skill，再处理任务。" if delegated
                else "需要与已绑定会话协作或响应用户明确提出的连接变更时先调用 load_skill。普通对话可以直接回答。"
                     "会话档案只作为选择执行者的参考。"
            )
            action = self._ask_model(prompt, [load], instruction=instruction)
        if isinstance(action, str):
            if delegated:
                raise ValueError("执行委托前须先加载会话协作 Skill")
            return None, action
        if self.model.supports_skill_tools and not action.get("tool_call_id"):
            raise ValueError("加载 Skill 的调用缺少工具调用编号")

        active_tools = tools
        instruction = (
            "根据已加载的 Skill 和本次任务，使用本次工具或直接返回产物。"
            "优先使用在线且宿主登记能力匹配的节点。档案自述可用于了解角色和特质。"
        )
        if self._skill is self._graph_skill:
            instruction += ("当前 Graph 已由宿主读取，详见 graph 字段。宿主代填版本、请求编号、绑定、"
                            "当前领取阶段及 upstream。执行任务时用 submit_result 回传或 decline_task 拒绝。")
        needs_lookup = delegated and self._knowledge is not None
        if needs_lookup:
            active_tools = [tool for tool in tools if tool["function"]["name"] != "submit_result"]
            active_tools.append(_tool("lookup_knowledge", "按主题查询本会话获准使用的知识库", {
                "topic": {"type": "string", "enum": list(self._knowledge.topics)},
            }))
            instruction = (
                "load_skill 已成功返回。本次可以调用系统列出的当前工具。"
                "如果任务属于当前知识库范围，先调用 lookup_knowledge 获取条目，不能直接用文字结束。"
                "任务缺少必要信息或超出职责时，调用相应的澄清或拒绝工具。"
            )
        loaded_skill = (action, self._skill.load())
        output = self._ask_model(prompt, active_tools, instruction=instruction, tool_result=loaded_skill)
        if needs_lookup and isinstance(output, str):
            output = self._ask_model(
                prompt, active_tools, tool_result=loaded_skill,
                instruction=instruction + "上一次没有收到工具调用。请调用本次可用工具。",
            )
            if isinstance(output, str):
                raise ValueError("知识库会话未在委托中查询、澄清或拒绝")
        if isinstance(output, dict) and output["name"] == "lookup_knowledge":
            if self.model.supports_skill_tools and not output.get("tool_call_id"):
                raise ValueError("查询知识库的调用缺少工具调用编号")
            entry = self._knowledge.lookup(output["arguments"]["topic"])
            output = self._ask_model(
                prompt, tools,
                instruction="使用查询到的知识库条目完成本次委托，通过 submit_result 回传。",
                tool_result=(output, json.dumps(entry, ensure_ascii=False)),
            )
        return (None, output) if isinstance(output, str) else (output["name"], output["arguments"])

    def _select_graph(self, snapshot, *, task=None):
        mode = (task if task is not None else snapshot).get("topology")
        if mode == "hybrid":
            self._skill = NodeSkill.from_file(HYBRID_SKILL_NAME, HYBRID_SKILL_PATH)
            return self.client.request("/graph")
        if mode != "graph":
            self._skill = self._tree_skill
            return None
        if self._graph_skill is None:
            self._graph_skill = NodeSkill.from_file(GRAPH_SKILL_NAME, GRAPH_SKILL_PATH)
        self._skill = self._graph_skill
        return self.client.request("/graph")

    def _graph_action(self, graph, name, args, upstream=None):
        if name == "configure_graph":
            return self.client.request("/graph", {**args, "revision": graph["revision"], "graph_id": graph["graph_id"]})
        if name == "read_graph_messages":
            return self.client.request("/graph/messages", args)
        common = {key: graph[key] for key in ("graph_id", "revision")}
        if name == "request_collaboration":
            bindings = {peer["session_id"]: peer["binding_id"] for peer in graph["peers"]}
            tasks = [{**item, "binding_id": bindings[item["peer_id"]]} for item in args["tasks"]]
            return self.client.dispatch("/graph/request", {**common, "dispatch_policy":args.get("dispatch_policy","atomic"), "tasks": tasks, "upstream": upstream})
        return self.client.dispatch("/graph/send", {**common, **args, "broadcast": name == "broadcast_message"})

    def _board_action(self, name, arguments):
        send = self.client.dispatch if name in ("dispatch_task", "board_request_change", "board_request_room", "board_publish", "board_request_help", "board_respond_help") else self.client.request
        return send(_BOARD_ACTIONS[name], arguments)

    def _dispatch(self, snapshot, action, arguments, upstream=None):
        bindings = {child["child_id"]: child["id"] for child in snapshot["children"]}
        common = {"topology_revision": snapshot["topology_revision"], "upstream": upstream}
        if action == "delegate_many":
            return self.client.dispatch("/delegate-many", {**common, "dispatch_policy":arguments.get("dispatch_policy","atomic"), "background": arguments.get("background", False), "tasks": [
                {**task, "binding_id": bindings[task["child_id"]]} for task in arguments["tasks"]
            ]})
        return self.client.dispatch("/delegate", {**common, **arguments,
                                                  "binding_id": bindings[arguments["child_id"]]})

    def _turn_stage(self, user_text, snapshot, replan):
        waiting_ids = [task["id"] for task in snapshot["awaiting_clarification"]]
        graph = self._select_graph(snapshot)
        tools = _graph_tools(graph) if graph else _delegation_tools(snapshot["children"])
        tools.extend(_probe_tools(snapshot["children"], graph))
        tools.extend(_board_tools(snapshot.get("board")))
        outstanding = {*self._pending_turns}
        for batch in self._pending_batches.values():
            outstanding.update(batch.tasks.keys() - batch.results.keys())
        if outstanding:
            tools.append(_tool("send_task_message", "给尚未结束的指定委托排入补充消息或问题。", {
                "task_id": {"type": "string", "enum": sorted(outstanding)},
                "kind": {"type": "string", "enum": ["note", "question", "answer", "progress"]},
                "text": {"type": "string"},
            }))
        if waiting_ids:
            tools.append(_tool("provide_clarification", "为子会话补充任务所需信息", {
                "task_id": {"type": "string", "enum": waiting_ids}, "context": {"type": "string"},
            }))
        context = {
            "history": self.history[-12:], "user_request": user_text,
            "children": snapshot["children"], "events": self._recent_events,
            "query_context": snapshot.get("query_context", {}),
        }
        if "board" in snapshot:
            context["board"] = snapshot["board"]
        if replan:
            context["topology_notice"] = "上一项操作因连接变化未提交。请根据最新连接重新判断并保留原要求。"
        if graph:
            context["graph"] = graph
        tree = self.client.request("/tree") if snapshot.get("can_manage_tree") else None
        if tree:
            context["tree"] = tree
            tools.extend(_tree_tools(tree))
        if snapshot.get("board", {}).get("exchange"):
            tools = [tool for tool in tools if tool["function"]["name"] in {
                "board_search", "board_retrieve", "board_overview", "board_publish", "board_exchange", "board_read"}]
        name, output = self._generate(json.dumps(context, ensure_ascii=False), tools)
        if name in _BOARD_ACTIONS:
            output = self._board_action(name, output)
        elif name in _GRAPH_ACTIONS:
            output = self._graph_action(graph, name, output)
        elif name in ("delegate", "delegate_many"):
            output = self._dispatch(snapshot, name, output)
        elif name:
            routes = {"request_recovery_probe": "/quota-probe",
                      "provide_clarification": "/clarify", "configure_tree": "/tree",
                      "move_tree_node": "/tree/move", "send_task_message": "/task-message"}
            if name in ("configure_tree", "move_tree_node"):
                output = {**output, "revision": tree["revision"]}
            send = self.client.dispatch if name == "send_task_message" else self.client.request
            output = send(routes[name], output)
        if name == "delegate":
            self._pending_turns[output["task_id"]] = user_text
        elif name in ("delegate_many", "request_collaboration", "board_schedule", "dispatch_task"):
            if not output["tasks"]:
                return output
            if not output["batch_id"]:
                self._pending_turns[output["tasks"][0]["task_id"]] = user_text
            else:
                key = "peer_id" if graph else "child_id"
                labels = ({peer["session_id"]: peer["label"] for peer in graph["peers"]} if graph else
                          {child["child_id"]: child["child_label"] for child in snapshot["children"]})
                tasks = {task["task_id"]: {key: task[key], "child_label": labels[task[key]]}
                         for task in output["tasks"]}
                self._pending_batches[output["batch_id"]] = PendingBatch(user_text, tasks)
        return output

    def turn(self, user_text):
        with self._stage_lock:
            events = []
            for replan in (False, True):
                snapshot = self._snapshot()
                events.extend(snapshot["events"])
                try:
                    output = self._turn_stage(user_text, snapshot, replan)
                except SessionTopologyChanged:
                    if replan:
                        raise
                else:
                    break
            self._remember({"user": user_text, "answer": output})
            return {"answer": output, "events": events}

    def request_peer(self, name, instruction):
        with self._stage_lock:
            graph = self._select_graph(self._snapshot())
            if not graph:
                raise ValueError("请先加入 Graph 协作组")
            matches = [peer["session_id"] for peer in graph["peers"]
                       if name in (peer["session_id"], peer["label"], peer.get("native_title"))]
            if len(matches) != 1:
                raise ValueError("请使用唯一的邻居名或会话 ID")
            receipt = self._graph_action(graph, "request_collaboration", {
                "tasks": [{"peer_id": matches[0], "instruction": instruction}],
            })
            self._pending_turns[receipt["tasks"][0]["task_id"]] = instruction
            return receipt

    def resume(self, event, session_id):
        """Resume the user turn associated with this exact child task."""
        kind = event["event"]
        ref = event.get("content")
        if kind.startswith("board_"):
            return {"notice": kind, "reference": ref}
        if isinstance(ref, dict) and "entry_id" in ref:
            if kind == "graph_message":
                board = self.client.request("/board/overview", {})
                if not board.get("run_id"):
                    return None
                record = self.client.request("/board/read", {"entry_id": ref["entry_id"], "run_id": board["run_id"]})
                event = dict(event, content=record["body"])
            elif event["parent_id"] == session_id and kind in FOLLOWUP_EVENTS:
                view = self.client.request("/task-status", {"task_id": event["task_id"]})
                if view["status"] != kind or (view["result_seq"] and view["result_seq"] != event["seq"]):
                    return None
                event = dict(event, content=view["result"])
        if kind == "graph_message" and event.get("content"):
            return {"graph_message": event["content"], "seq": event["seq"]}
        if event["parent_id"] != session_id or kind not in FOLLOWUP_EVENTS:
            return None
        with self._stage_lock:
            task_id = event["task_id"]
            batch_id = event.get("batch_id")
            if batch_id in self._pending_batches:
                return self._resume_batch(event, batch_id)
            if task_id not in self._pending_turns:
                return None
            question = self._pending_turns[task_id]
            prompt = json.dumps({"user_request": question, "child_event": event}, ensure_ascii=False)
            if kind == "needs_clarification":
                return self._resume_clarification(task_id, prompt, event["seq"])
            if kind == "extension_requested":
                return self._resume_extension(task_id, prompt, event["seq"])
            if kind == "completed" and event.get("content"):
                try:
                    output = self._ask_model(
                        prompt, [], instruction="这是子任务结束后自动开始的汇总阶段。"
                        "按原用户问题和这条委托结果给出最终答复。结果不足时说明缺失，勿编造。",
                    )
                except (ModelError, ValueError, OSError):
                    output = "自动汇总失败，以下是本次子任务的原始回包。\n" + event["content"]["output"]
            elif kind == "completed":
                output = "子任务已完成，回包正文已不可用。"
            elif kind == "overall_timeout":
                recovered = (event.get("content") or {}).get("subtask_results", [])
                output = ("子任务已到硬截止，以下为恢复的下游成果。\n" + "\n".join(
                    item["content"]["output"] for item in recovered
                )) if recovered else "子任务已用完总时限，未收到可用于汇总的产物。"
            else:
                detail = (event.get("content") or {}).get("reason")
                output = "这次委托未得到可用结果。" + (detail or f"任务状态为 {kind}。")
            del self._pending_turns[task_id]
            self._remember({"task_id": task_id, "answer": output})
            return {"task_id": task_id, "answer": output}

    def _resume_clarification(self, task_id, prompt, event_seq):
        tools = [_tool("provide_clarification", "利用已知信息补充子任务所需的一项澄清", {
            "task_id": {"type": "string", "enum": [task_id]}, "context": {"type": "string"},
        })]
        name, output = self._generate(prompt, tools)
        if name:
            reply = self.client.request("/clarify", {**output, "event_seq": event_seq})
            if reply["status"] != "queued":
                return None
            return {"task_id": task_id, "progress": "已向子会话补充澄清"}
        return {"task_id": task_id, "progress": output}

    def _resume_batch(self, event, batch_id):
        batch = self._pending_batches[batch_id]
        task_id = event["task_id"]
        if task_id not in batch.tasks or task_id in batch.results:
            return None
        if event["event"] == "needs_clarification":
            prompt = json.dumps({"user_request": batch.question, "child_event": event}, ensure_ascii=False)
            return self._resume_clarification(task_id, prompt, event["seq"])
        if event["event"] == "extension_requested":
            prompt = json.dumps({"user_request": batch.question, "child_event": event}, ensure_ascii=False)
            return self._resume_extension(task_id, prompt, event["seq"])
        batch.results[task_id] = {**batch.tasks[task_id], "task_id": task_id,
                                  "status": event["event"], "result": event["content"]}
        if len(batch.results) < len(batch.tasks):
            if "peer_id" in batch.tasks[task_id]:
                return {"batch_id": batch_id, "progress": batch.results[task_id],
                        "pending": len(batch.tasks) - len(batch.results)}
            return None
        results = [batch.results[key] for key in batch.tasks]
        usable = [item for item in results if item["status"] == "completed" and (item["result"] or {}).get("output")]
        received = {item["task_id"] for item in usable}
        missing = [{key: item[key] for key in ("task_id", "child_label", "status")}
                   for item in results if item["task_id"] not in received]
        if usable:
            prompt = json.dumps({"user_request": batch.question, "child_results": results}, ensure_ascii=False)
            try:
                answer = self._ask_model(
                    prompt, [], instruction="整批任务已结束。按原问题汇总收到的产物，明确指出失败或缺失的分工。",
                )
            except (ModelError, ValueError, OSError):
                answer = "自动汇总失败。已收到的子任务产物如下。\n" + "\n".join(
                    item["child_label"] + " | " + item["result"]["output"] for item in usable
                )
        else:
            answer = "本次批量委托未收到可用产物。"
        del self._pending_batches[batch_id]
        self._remember({"batch_id": batch_id, "answer": answer})
        return {"batch_id": batch_id, "answer": answer, "missing": missing}

    def step(self, *, received=None):
        if received is not None and not received["has_queued_work"] and self._outgoing_result is None:
            return {"task": None, "events": received["events"]}
        with self._stage_lock:
            snapshot = self._snapshot() if received is None else received
            if self._outgoing_result is not None:
                reply = self._flush_result()
                return {"task": reply["task_id"], "events": snapshot["events"], **reply}
            task = self.client.request("/claim", {})["task"]
            if task is None:
                return {"task": None, "events": snapshot["events"]}
            outcome = self._work_on_task(snapshot, task)
            return {"task": task["task_id"], "events": snapshot["events"], **outcome}

    def _resume_extension(self, task_id, prompt, event_seq):
        name, output = self._generate(prompt, [_extension_decision_tool([task_id])])
        if not name:
            return {"task_id": task_id, "progress": output}
        decision = self.client.request("/extension-decision", {**output, "event_seq": event_seq})
        return {"task_id": task_id, "progress": decision}

    def _task_action(self, snapshot, task, replan, graph=None):
        tools = [
            _tool("submit_result", "提交当前任务的产物", {"output": {"type": "string"}}),
            _tool("request_clarification", "向任务的发起者提一个必要问题", {"question": {"type": "string"}}),
            _tool("decline_task", "任务与当前职责冲突或无法接受时说明理由", {"reason": {"type": "string"}}),
            _tool("request_time_extension", "阶段截止前申请续跑时间，获批后继续。", {
                "requested_seconds": {"type": "integer", "minimum": 1},
                "reason": {"type": "string"}, "progress": {"type": "string"},
            }),
        ]
        cursor = {"type": "integer", "minimum": 0}
        tools.extend([
            _tool("read_task_updates", "立即读取入站消息及已经到达的下级回包。处理后用 next_after 继续读取。", {"after": cursor}),
            _tool("wait_task_updates", "空闲时等待第一条更新，同时留下续跑所需进展。", {
                "after": cursor, "progress": {"type": "string", "maxLength": 8000},
            }),
            _tool("send_task_message", "给指定委托的另一方排入消息。", {
                "task_id": {"type": "string"}, "kind": {"type": "string", "enum": ["note", "question", "answer", "progress"]},
                "text": {"type": "string"},
            }),
        ])
        wait_tool = next(tool for tool in tools if tool["function"]["name"]=="wait_task_updates")
        wait_tool["function"]["parameters"]["properties"]["board_refs"] = {
            "type":"array","items":{"type":"string"},"maxItems":32}
        children = snapshot["children"]
        tools.extend(_probe_tools(children, graph))
        tools.extend(_board_tools(snapshot.get("board")))
        tools.extend(_graph_tools(graph, nested=True) if graph else _delegation_tools(children, nested=True))
        questions = [result["task_id"] for result in task.get("subtask_results", [])
                     if result["status"] == "needs_clarification"]
        extension_ids = [result["task_id"] for result in task.get("subtask_results", [])
                         if result["status"] == "extension_requested"]
        if extension_ids:
            tools.append(_extension_decision_tool(extension_ids))
        if questions:
            tools.append(_tool("clarify_subtask", "给当前委托关联的子任务补充一次澄清", {
                "task_id": {"type": "string", "enum": questions}, "context": {"type": "string"},
            }))
        now = time()
        if "hard_deadline_at" in task:
            task["hard_remaining_seconds"] = round(max(0, task["hard_deadline_at"] - now), 2)
        context = {"task": {**task, "remaining_seconds": round(max(0, task["overall_deadline_at"] - now), 2),
                            "stage_remaining_seconds": round(max(0, task["deadline"] - now), 2)},
                   "children": children, "history": self.history[-12:],
                   "query_context": snapshot.get("query_context", {})}
        if graph:
            context["graph"] = graph
        if replan:
            context["topology_notice"] = "上一项操作因绑定变化未发出。请用最新连接继续原任务。"
        return self._generate(json.dumps(context, ensure_ascii=False), tools, delegated=True)

    @staticmethod
    def _record_questions(task, update):
        """Expose questions arriving between model calls, including during active work."""
        for item in update.get("updates", []):
            if item["event"] not in ("needs_clarification", "extension_requested"):
                continue
            results = task.setdefault("subtask_results", [])
            if not any(entry.get("event_seq") == item["seq"] for entry in results):
                results[:] = [entry for entry in results if entry["task_id"] != item["task_id"]]
                results.append({**item, "event_seq": item["seq"], "status": item["event"]})

    def _work_on_task(self, snapshot, task):
        budget = StageBudget(snapshot["session_id"], task["stage"] - 1,
                             monotonic() + max(0, task.get("hard_deadline_at", task["deadline"]) - time()), Event())
        token = current_stage.set(budget)
        upstream = {key: task[key] for key in ("task_id", "attempt", "stage")}
        task = dict(task)
        actions = []
        try:
            graph = self._select_graph(snapshot, task=task)
            while True:
                for replan in (False, True):
                    if replan:
                        snapshot = call_model(self._snapshot)
                        graph = self._select_graph(snapshot, task=task)
                    name, output = call_model(self._task_action, snapshot, task, replan, graph)
                    if name not in _BOARD_ACTIONS and name not in _GRAPH_ACTIONS and name not in ("delegate", "delegate_many"):
                        break
                    try:
                        if name in _BOARD_ACTIONS:
                            if name in ("board_schedule", "dispatch_task"):
                                output["upstream"]=upstream
                            downstream = self._board_action(name, output)
                        elif name in _GRAPH_ACTIONS:
                            if name in ("send_peer_message", "broadcast_message"):
                                output.setdefault("topic_id", task["topic_id"])
                            downstream = self._graph_action(graph, name, output, upstream)
                        else:
                            downstream = self._dispatch(snapshot, name, output, upstream)
                    except SessionTopologyChanged:
                        if replan:
                            raise
                    except SessionRequestError as exc:
                        if (not graph and name not in _BOARD_ACTIONS) or exc.status not in (403, 409):
                            raise
                        downstream = {"status": "not_sent", "error": str(exc)}
                        break
                    else:
                        break
                if name in ("delegate", "delegate_many") and not output.get("background"):
                    return {"task_id": task["task_id"], "status": "waiting_subtask",
                            **({"subtask_id": downstream["task_id"]} if name == "delegate"
                               else {"batch_id": downstream["batch_id"]})}
                if name in ("delegate", "delegate_many") or name in _GRAPH_ACTIONS or name in _BOARD_ACTIONS:
                    update = downstream
                elif name == "request_recovery_probe":
                    update = self.client.request("/quota-probe", output)
                elif name == "read_task_updates":
                    update = self.client.request("/task-updates", {"task_id": task["task_id"], **output})
                elif name == "wait_task_updates":
                    update = self.client.request("/wait-updates", {"upstream": upstream, **output})
                    if update["status"] == "waiting_subtask":
                        return {"task_id": task["task_id"], **update}
                elif name == "send_task_message":
                    update = self.client.dispatch("/task-message", output)
                elif name in ("clarify_subtask", "decide_time_extension"):
                    item = next(item for item in task["subtask_results"] if item["task_id"] == output["task_id"])
                    endpoint = "/clarify" if name == "clarify_subtask" else "/extension-decision"
                    update = self.client.request(endpoint, {**output, "upstream": upstream,
                                                           "event_seq": item.get("event_seq")})
                    # The host remembers whether this specific delegation yielded the upstream stage.
                    upstream_status = update.get("upstream_status", "running" if graph else "waiting_subtask")
                    if upstream_status not in ("running", "overdue"):
                        return {"task_id": task["task_id"], "status": upstream_status, "subtask_id": update["task_id"]}
                    item["status"] = update["status"]
                else:
                    break
                self._record_questions(task, update)
                actions.append({"tool": name, "response": update})
                del actions[:-8]
                task["recent_actions"] = actions
            if name == "request_time_extension":
                return self.client.request("/extension-request", {**upstream, **output})
            if name == "request_clarification":
                status, content = "needs_clarification", output["question"]
            elif name == "decline_task":
                status, content = "declined", output["reason"]
            else:
                status, content = "completed", output["output"] if name == "submit_result" else output
            if not content.strip() or len(content) > 16000:
                raise ValueError("模型产物为空或过长")
        except SessionTopologyChanged:
            status, content = "failed", "重试期间连接再次改变，当前阶段未能派发子任务。"
        except (ModelError, RuntimeError, ValueError, TimeoutError, SessionRequestError):
            status, content = "failed", "当前阶段未能生成有效的任务产物。"
        finally:
            current_stage.reset(token)
        self._outgoing_result = {
            **upstream, "status": status, "content": content,
        }
        return self._flush_result()

    def _flush_result(self):
        payload = self._outgoing_result
        slot = self.client.request("/result-slot", {key: payload[key] for key in ("task_id", "attempt", "stage")})
        if slot["signal"] == "busy":
            return slot
        if slot["status"] in ("running", "overdue", "buffered"):
            reply = self.client.request("/result", payload)
            if reply["status"] == "buffered":
                return reply
        else:
            reply = {"task_id": slot["task_id"], "status": slot["status"]}
        self._outgoing_result = None
        if reply["status"] == "completed":
            self._remember({"task_id": payload["task_id"], "answer": payload["content"]})
        return {**reply, "content": payload["content"]} if reply["status"] == payload["status"] else reply
