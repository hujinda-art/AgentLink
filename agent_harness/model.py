import json
import os
import urllib.request
from time import monotonic

from agent_sessions.pipeline import RequestWindow

from agent_tree.execution import StageTimeout, model_timeout


class ModelError(Exception):
    pass


class Model:
    """Use an explicitly selected demo backend or an OpenAI-compatible API."""

    def __init__(self):
        self.backend = os.getenv("AGENT_MODEL_BACKEND", "demo").lower()
        self.base_url = os.getenv("MODEL_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        self.model = os.getenv("MODEL_NAME", "")
        self.key = os.getenv("MODEL_API_KEY", "")
        self.window = RequestWindow(int(os.getenv("AGENT_MODEL_CONCURRENCY", "3")))
        skill_tool_mode = os.getenv("AGENT_SKILL_TOOL_MODE", "native").strip().lower()
        if skill_tool_mode not in ("native", "text"):
            raise ValueError("AGENT_SKILL_TOOL_MODE must be native or text")
        self.supports_skill_tools = skill_tool_mode == "native"
        if self.backend not in ("demo", "openai_compatible"):
            raise ValueError("AGENT_MODEL_BACKEND must be demo or openai_compatible")
        if self.backend == "openai_compatible" and (not self.model or not self.key):
            raise ValueError("MODEL_NAME and MODEL_API_KEY are required for openai_compatible")

    def answer(self, role, prompt):
        return self._answer(role, prompt)

    def answer_with_skill_tool(self, role, prompt, skill_name):
        return self._answer(role, prompt, skill_name=skill_name)

    def choose_action(self, role, prompt, tools, *, tool_result=None):
        """Return a text answer or one function call for an interactive stage."""
        results = () if tool_result is None else (tool_result,)
        output = self.choose_actions(role, prompt, tools, tool_results=results)
        if isinstance(output, str):
            return output
        if len(output) != 1:
            raise ModelError("当前阶段只接受一个模型工具调用。")
        return output[0]

    def choose_actions(self, role, prompt, tools, *, tool_results=()):
        """Return the function calls from one model turn, or a text answer."""
        if self.backend == "demo":
            return self.answer(role, prompt)
        try:
            followup = []
            if tool_results:
                followup.append({
                    "role": "assistant", "content": None, "tool_calls": [{
                        "id": action["tool_call_id"], "type": "function",
                        "function": {"name": action["name"], "arguments": json.dumps(action["arguments"])},
                    } for action, _ in tool_results],
                })
                followup.extend(
                    {"role": "tool", "tool_call_id": action["tool_call_id"], "content": content}
                    for action, content in tool_results
                )
            message = self._request(role, prompt, tools, followup=followup)
            calls = message.get("tool_calls")
            if not calls:
                return self._content(message)
            actions = []
            for call in calls:
                function = call["function"]
                args = json.loads(function["arguments"])
                if not isinstance(args, dict):
                    raise ValueError("Function arguments must be an object")
                actions.append({"name": function["name"], "arguments": args, "tool_call_id": call["id"]})
            return actions
        except StageTimeout:
            raise
        except Exception as exc:
            raise ModelError("模型请求失败，请检查服务地址、模型配置和服务状态。") from exc

    def _answer(self, role, prompt, *, skill_name=None):
        if self.backend == "demo":
            return "[演示模式] 已完成调用。请配置真实模型以生成实际回答。"
        tools = []
        if skill_name is not None:
            tools = [{
                "type": "function",
                "function": {
                    "name": "load_skill",
                    "description": "Load the current node's Skill body before doing the stage task.",
                    "parameters": {
                        "type": "object",
                        "properties": {"name": {"type": "string", "enum": [skill_name]}},
                        "required": ["name"],
                        "additionalProperties": False,
                    },
                },
            }]
        try:
            message = self._request(role, prompt, tools)
            calls = message.get("tool_calls")
            if calls:
                if skill_name is None or len(calls) != 1:
                    raise ValueError("Unexpected tool calls")
                function = calls[0]["function"]
                if function["name"] != "load_skill":
                    raise ValueError("Unknown tool")
                args = json.loads(function["arguments"])
                if args != {"name": skill_name}:
                    raise ValueError("Invalid load_skill arguments")
                return json.dumps({"load_skill": skill_name})
            return self._content(message)
        except StageTimeout:
            raise
        except Exception as exc:
            raise ModelError("模型请求失败，请检查服务地址、模型配置和服务状态。") from exc

    def _request(self, role, prompt, tools, *, followup=()):
        payload = {"model": self.model, "messages": [
            {"role": "system", "content": role}, {"role": "user", "content": prompt}
        ]}
        payload["messages"].extend(followup)
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        request = urllib.request.Request(
            self.base_url + "/chat/completions", data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.key},
        )
        def send(remaining):
            with urllib.request.urlopen(request, timeout=model_timeout(remaining)) as response:
                return json.load(response)["choices"][0]["message"]

        return self.window.call(send, deadline=monotonic()+model_timeout(60))

    @staticmethod
    def _content(message):
        answer = message["content"]
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("empty model response")
        return answer
