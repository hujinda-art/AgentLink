from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from math import isfinite
from threading import Event, Lock
from time import monotonic

from .execution import (
    CLARIFICATION_PROMPT, NeedsClarification, StageBudget, StageTimeout,
    call_model, clarification_question, current_stage, structured_response,
)
from .skills import NodeSkill, skill_request


@dataclass(frozen=True)
class AgentStage:
    task_instruction: str
    wait_for: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentSpec:
    role_prompt: str
    task_instruction: str
    children: tuple[str, ...] = ()
    stages: tuple[AgentStage, ...] = ()
    skill: NodeSkill | None = None

    def system_prompt(self, *, native_tool=False):
        if self.skill is None:
            return self.role_prompt
        return (
            f"{self.role_prompt}\n\n{self.skill.discovery_prompt(native_tool=native_tool)}"
            f"\n\n{CLARIFICATION_PROMPT}"
        )


class TreeWorkflow:
    """Run a fixed tree with explicit dependencies between model calls."""

    def __init__(
        self,
        root: str,
        agents: Mapping[str, AgentSpec],
        generate: Callable[[str, str], str],
        *,
        max_workers: int = 3,
        generate_with_skill_tool: Callable[[str, str, str], str] | None = None,
        stage_timeout: float = 90,
    ):
        if not isfinite(stage_timeout) or stage_timeout <= 0:
            raise ValueError("Tree stage timeout must be a finite positive number")
        self._stage_timeout = stage_timeout
        self.root = root
        self._agents = dict(agents)
        self._generate = generate
        self._generate_with_skill_tool = generate_with_skill_tool
        self._parents = self._validate_tree()
        self._stage_dependencies = self._build_stage_dependencies()
        self._executor = ThreadPoolExecutor(max_workers=max_workers)

    def _dependencies(self):
        return {agent_id: spec.children for agent_id, spec in self._agents.items()}

    def _validate_tree(self):
        if self.root not in self._agents:
            raise ValueError("Tree root must be a registered agent")
        parents = {self.root: None}
        for agent_id, spec in self._agents.items():
            for child in spec.children:
                if child not in self._agents:
                    raise ValueError(f"Unknown child agent: {child}")
                if child in parents:
                    raise ValueError(f"Agent already has a parent or is the root: {child}")
                parents[child] = agent_id
        if parents.keys() != self._agents.keys():
            raise ValueError("Every non-root agent must have a parent")
        try:
            TopologicalSorter(self._dependencies()).prepare()
        except CycleError as exc:
            raise ValueError("Agent tree must not contain cycles") from exc
        return parents

    def _build_stage_dependencies(self):
        dependencies = {}
        for agent_id, spec in self._agents.items():
            stage_waits = [stage.wait_for for stage in spec.stages] + [spec.children]
            for index, children in enumerate(stage_waits):
                if not set(children).issubset(spec.children):
                    raise ValueError(f"Agent {agent_id} can only wait for its direct children")
                required = [self._final_stage(child) for child in children]
                if index:
                    required.append((agent_id, index - 1))
                dependencies[agent_id, index] = tuple(required)
        return dependencies

    def _final_stage(self, agent_id):
        return agent_id, len(self._agents[agent_id].stages)

    def describe(self):
        return [
            {"id": agent_id,
             "role": spec.system_prompt(native_tool=self._generate_with_skill_tool is not None),
             "parent_id": self._parents[agent_id]}
            for agent_id, spec in self._agents.items()
        ]

    def run(self, goal: str, *, on_event: Callable[[dict], None] | None = None) -> str:
        """Return the root answer. An optional event sink must accept concurrent calls."""
        order = TopologicalSorter(self._stage_dependencies)
        order.prepare()
        results = {}
        loaded_skills = {}
        result_lock = Lock()
        event_lock = Lock()
        cancelled = Event()
        pending = {}

        def emit(event):
            if on_event is not None:
                with event_lock:
                    if not cancelled.is_set():
                        on_event(event)

        try:
            while order.is_active():
                for stage_key in order.get_ready():
                    agent_id, index = stage_key
                    spec = self._agents[agent_id]
                    instruction = (
                        spec.stages[index].task_instruction if index < len(spec.stages)
                        else spec.task_instruction
                    )
                    parent_id = self._parents[agent_id]
                    if parent_id is not None:
                        emit({
                            "event": "task_dispatched", "sender_id": parent_id,
                            "recipient_id": agent_id, "stage_index": index,
                            "source": "configured_tree",
                            "task": {"question": goal, "instruction": instruction},
                        })
                    budget = StageBudget(*stage_key, monotonic() + self._stage_timeout, cancelled)
                    future = self._executor.submit(
                        self._run_stage, goal, instruction, budget, results, loaded_skills, result_lock, emit
                    )
                    pending[future] = budget
                deadline = min(budget.deadline for budget in pending.values())
                finished, _ = wait(
                    pending, timeout=max(0, deadline - monotonic()), return_when=FIRST_COMPLETED
                )
                for future in finished:
                    budget = pending.pop(future)
                    future.result()
                    order.done((budget.agent_id, budget.stage_index))
                for future, budget in pending.items():
                    if not future.done():
                        budget.remaining()
            return results[self._final_stage(self.root)]
        except StageTimeout as exc:
            emit({"event": "stage_timeout", "agent_id": exc.agent_id,
                  "stage_index": exc.stage_index, "timeout_seconds": self._stage_timeout})
            raise
        finally:
            with event_lock:
                cancelled.set()
            for future in pending:
                future.cancel()

    def _run_stage(self, goal, instruction, budget, results, loaded_skills, result_lock, emit):
        token = current_stage.set(budget)
        try:
            self._execute_stage(goal, instruction, budget, results, loaded_skills, result_lock, emit)
        finally:
            current_stage.reset(token)

    def _execute_stage(self, goal, instruction, budget, results, loaded_skills, result_lock, emit):
        budget.remaining()
        agent_id, index = budget.agent_id, budget.stage_index
        spec = self._agents[agent_id]
        with result_lock:
            # Freeze this call's inputs. Children may publish new results while it runs.
            child_results = {}
            for child in spec.children:
                final = self._final_stage(child)
                if final in results:
                    child_results[child] = results[final]
            previous_outputs = [results[agent_id, step] for step in range(index)]
            skill_body = loaded_skills.get(agent_id)

        sections = [f"用户问题：\n{goal}", f"本次任务：\n{instruction}"]
        if previous_outputs:
            previous = "\n\n".join(previous_outputs)
            sections.append(f"你在先前阶段的输出：\n{previous}")
        if child_results:
            evidence = "\n\n".join(f"{child}：\n{result}" for child, result in child_results.items())
            sections.append(f"直接下级提供的参考材料：\n{evidence}")
        is_final = index == len(spec.stages)
        stage = {"agent_id": agent_id, "stage_index": index, "final_stage": is_final}
        emit({
            "event": "stage_started", **stage,
            "instruction": instruction, "child_results": dict(child_results),
        })
        started = monotonic()
        try:
            task_prompt = "\n\n".join(sections)
            output, skill_body = self._generate_with_skill(spec, task_prompt, skill_body)
            question = clarification_question(output)
            if question is not None:
                parent_id = self._parents[agent_id]
                emit({"event": "clarification_requested", **stage, "recipient_id": parent_id,
                      "question": question})
                if parent_id is None:
                    raise NeedsClarification(question)
                parent_spec = self._agents[parent_id]
                with result_lock:
                    parent_material = [
                        results[parent_id, step] for step in range(len(parent_spec.stages))
                        if (parent_id, step) in results
                    ]
                    for child in parent_spec.children:
                        if child != agent_id and self._final_stage(child) in results:
                            parent_material.append(f"{child}：{results[self._final_stage(child)]}")
                context = self._clarify(parent_id, task_prompt, question, parent_material)
                emit({"event": "clarification_provided", **stage, "sender_id": parent_id,
                      "content": context})
                retry_prompt = f"{task_prompt}\n\n直属上级补充信息：\n{context}"
                output, skill_body = self._generate_with_skill(spec, retry_prompt, skill_body)
                retry_question = clarification_question(output)
                if retry_question is not None:
                    raise NeedsClarification(retry_question)
            budget.remaining()
        except NeedsClarification as exc:
            emit({"event": "clarification_needed_from_user", **stage, "question": exc.question})
            raise
        except StageTimeout:
            raise
        except Exception as exc:
            emit({
                "event": "stage_failed", **stage,
                "elapsed_seconds": monotonic() - started, "error_type": type(exc).__name__,
            })
            raise
        emit({
            "event": "stage_finished", **stage,
            "recipient_id": self._parents[agent_id] if is_final else None,
            "elapsed_seconds": monotonic() - started, "output": output,
        })
        with result_lock:
            results[agent_id, index] = output
            if skill_body is not None:
                loaded_skills[agent_id] = skill_body

    def _generate_with_skill(self, spec, task_prompt, skill_body):
        if spec.skill is None:
            return call_model(self._generate, spec.role_prompt,
                              f"{task_prompt}\n\n{CLARIFICATION_PROMPT}"), None

        if skill_body is None:
            if self._generate_with_skill_tool is None:
                output = call_model(self._generate, spec.system_prompt(), task_prompt)
            else:
                system_prompt = spec.system_prompt(native_tool=True)
                output = call_model(
                    self._generate_with_skill_tool, system_prompt, task_prompt, spec.skill.name
                )
            requested = skill_request(output)
            if requested is None:
                return output, None
            if requested != spec.skill.name:
                raise RuntimeError(f"Node may only load its assigned Skill: {spec.skill.name}")
            skill_body = spec.skill.load()

        system_prompt = f"{spec.role_prompt}\n\n已加载 Skill：{spec.skill.name}\n{skill_body}"
        system_prompt += (
            "\n\n当前工具列表为空。按本次阶段任务直接返回产物。"
            "委托、等待和结果回传由预配置的调度器管理。"
        )
        output = call_model(self._generate, f"{system_prompt}\n\n{CLARIFICATION_PROMPT}", task_prompt)
        if skill_request(output) is not None:
            raise RuntimeError(f"Skill already loaded: {spec.skill.name}")
        return output, skill_body

    def _clarify(self, parent_id, child_task, question, parent_material):
        system = (
            f"{self._agents[parent_id].role_prompt}\n\n你正在为直属子节点补充任务信息。"
            '仅使用任务中已有的信息，能补充时只返回 {"status":"clarified","context":"补充内容"}。'
            '需要用户提供信息时，只返回 {"status":"needs_clarification","question":"向用户提出的具体问题"}。'
        )
        task = f"子节点收到的任务和材料：\n{child_task}\n\n子节点需要澄清：\n{question}"
        if parent_material:
            task += "\n\n你已有的材料：\n" + "\n\n".join(parent_material)
        output = call_model(self._generate, system, task)
        user_question = clarification_question(output)
        if user_question is not None:
            raise NeedsClarification(user_question)
        response = structured_response(output)
        context = response.get("context")
        if response.get("status") != "clarified" or not isinstance(context, str) or not context.strip():
            raise NeedsClarification(question)
        return context.strip()

    def close(self, *, wait=True):
        self._executor.shutdown(wait=wait, cancel_futures=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close(wait=exc_info[0] is None)
