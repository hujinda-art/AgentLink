"""Turn one claimed Tree task into one DSH turn and normalize its outcome."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from agentlink.sessions.collaboration_skill import load_session_skill
from .acp import AcpClient, AcpError, AcpTimeout

LOG = logging.getLogger("tree_node_dsh.runner")

MAX_CONTENT = 16000
CLARIFICATION_PREFIX = "NEEDS_CLARIFICATION:"
DECLINE_PREFIX = "DECLINED:"


@dataclass
class TaskOutcome:
    status: str
    content: str
    elapsed: float
    stop_reason: str = ""
    detail: str = ""


def build_prompt(task, budget_seconds):
    skill = load_session_skill(task.get("topology", "tree"))
    parts = [
        "【DSH ACP 执行环境】宿主已领取本阶段并代为回传。你只负责当前任务，无会话协作工具。"
        "遵循共享规范中适用于执行者的部分，交付格式以末尾的执行约束为准。",
        f"【共享 Skill · {skill['name']}】",
        skill["body"],
        "",
        "【任务指令】",
        (task.get("instruction") or "").strip() or "（上级未提供指令）",
        task.get("workspace_notice", ""),
        "只读文件 " + repr(task.get("read_files", [])) if task.get("read_files") else "",
        "可写文件 " + repr(task.get("write_files", [])) if task.get("write_files") else "",
    ]
    context = (task.get("context") or "").strip()
    if context:
        parts += ["", "【任务上下文】", context]
    for key in ("clarification", "update_checkpoint", "task_updates", "extension", "recovery"):
        if task.get(key):
            parts.append(f"{key} = {task[key]}")
    subtask_results = task.get("subtask_results") or []
    if subtask_results:
        parts += ["", "【已到达的下级结果】"]
        for item in subtask_results:
            content = item.get("content") or {}
            body = content.get("output") or content.get("question") or content.get("reason") or ""
            parts.append(f"- {item.get('task_id')} / {item.get('child_id')} / {item.get('status')}：{body}")
    parts += [
        "",
        "【执行约束】",
        "- 本阶段只处理上述任务；不要向其他节点派发委托，也不要修改 Tree 服务端代码。",
        "- 需要写文件时只在任务允许的范围内操作；只读任务不要写文件。",
        f"- 本阶段最迟在约 {max(0, int(budget_seconds))} 秒内交付。",
        "- 完成后用一段可直接回传的最终答复结束，只输出答复正文，不要附加过程说明或元信息。",
        f"- 若缺少无法自行获得的关键信息，只输出一行：{CLARIFICATION_PREFIX} <具体问题>。",
        f"- 若任务与职责冲突而无法执行，只输出一行：{DECLINE_PREFIX} <理由>。",
    ]
    return "\n".join(parts)


def _cap(content):
    content = (content or "").strip()
    if len(content) <= MAX_CONTENT:
        return content
    return content[: MAX_CONTENT - 40].rstrip() + "\n\n…（内容超过 16000 字符，已截断）"


class DshRunner:
    def __init__(self, acp: AcpClient, *, safety_margin=5.0, store=None, cwd=None):
        self.acp = acp
        self.safety_margin = safety_margin
        self.store = store
        self.cwd = cwd

    def _persist_session(self):
        if self.store is None or not self.acp.opened_session_id:
            return
        state = self.store.load()
        dsh = {"session_id": self.acp.opened_session_id, "cwd": self.cwd}
        if self.acp.require_existing_session:
            dsh["require_existing_session"] = True
        if state.get("dsh") == dsh:
            return
        state["dsh"] = dsh
        self.store.save(state)
        LOG.info("已记录 DSH 会话 %s，后续任务与重启会复用它", self.acp.session_id)

    @property
    def guarded(self):
        return bool(getattr(self.acp, "require_existing_session", False))

    def acquire_original(self):
        self.acp.ensure()

    def release_original(self):
        self.acp.release_session()

    def run(self, task, budget_seconds):
        started = time.monotonic()
        prompt = build_prompt(task, budget_seconds)
        timeout = max(5.0, budget_seconds - self.safety_margin)
        try:
            try:
                result = self.acp.prompt(prompt, timeout)
            finally:
                try:
                    self._persist_session()
                finally:
                    if self.guarded:
                        self.release_original()
        except AcpTimeout as exc:
            elapsed = time.monotonic() - started
            partial = _cap(exc.partial)
            content = f"DSH 执行超过本阶段时限（约 {int(budget_seconds)} 秒），任务未完成。"
            if partial:
                content += "\n\n已产生的部分输出：\n" + partial
            return TaskOutcome("failed", content, elapsed, "timeout", str(exc))
        except AcpError as exc:
            elapsed = time.monotonic() - started
            detail = (exc.data or {}).get("details") if isinstance(exc.data, dict) else None
            message = detail or exc.message
            return TaskOutcome("failed", f"DSH 执行失败：{message}", elapsed, "error", str(message))

        elapsed = time.monotonic() - started
        text = _cap(result.text)
        if not text:
            return TaskOutcome("failed", "DSH 未产生可回传的文本输出。", elapsed, result.stop_reason)

        if text.startswith(CLARIFICATION_PREFIX):
            question = text[len(CLARIFICATION_PREFIX):].strip() or "请补充任务所需信息。"
            return TaskOutcome("needs_clarification", question, elapsed, result.stop_reason)
        if text.startswith(DECLINE_PREFIX):
            reason = text[len(DECLINE_PREFIX):].strip() or "当前职责无法执行该任务。"
            return TaskOutcome("declined", reason, elapsed, result.stop_reason)
        if result.stop_reason != "end_turn":
            return TaskOutcome("failed", text, elapsed, result.stop_reason,
                               f"回合以 {result.stop_reason} 结束")
        return TaskOutcome("completed", text, elapsed, result.stop_reason)
