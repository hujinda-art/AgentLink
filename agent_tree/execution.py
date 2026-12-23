import json
from concurrent.futures import CancelledError
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Event
from time import monotonic


CLARIFICATION_PROMPT = (
    '如果缺少完成本阶段所必需的信息，请只返回 JSON '
    '{"status":"needs_clarification","question":"需要补充的一个具体问题"}。'
    '已有材料足够时，直接返回阶段产物。'
)


class NeedsClarification(Exception):
    def __init__(self, question):
        super().__init__(question)
        self.question = question


class StageTimeout(TimeoutError):
    def __init__(self, agent_id, stage_index):
        super().__init__(f"节点 {agent_id} 的阶段 {stage_index} 超时。")
        self.agent_id = agent_id
        self.stage_index = stage_index


@dataclass(frozen=True)
class StageBudget:
    agent_id: str
    stage_index: int
    deadline: float
    cancelled: Event

    def remaining(self):
        if self.cancelled.is_set():
            raise CancelledError()
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise StageTimeout(self.agent_id, self.stage_index)
        return remaining


current_stage = ContextVar("current_tree_stage", default=None)


def model_timeout(default):
    stage = current_stage.get()
    return min(default, stage.remaining()) if stage else default


def call_model(callback, *args):
    stage = current_stage.get()
    stage.remaining()
    try:
        result = callback(*args)
    except Exception:
        stage.remaining()
        raise
    stage.remaining()
    return result


def structured_response(output):
    text = output.strip()
    if text.startswith(("```json\n", "```\n")) and text.endswith("\n```"):
        text = text.split("\n", 1)[1][:-4].strip()
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def clarification_question(output):
    response = structured_response(output)
    if response.get("status") != "needs_clarification":
        return None
    question = response.get("question")
    if not isinstance(question, str) or not question.strip():
        raise RuntimeError("Missing question in needs_clarification response")
    return question.strip()
