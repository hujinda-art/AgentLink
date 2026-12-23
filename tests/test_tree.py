import json
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from agent_harness.model import Model
from agent_tree import AgentSpec, AgentStage, NeedsClarification, StageTimeout, TreeWorkflow, create_question_tree
from agent_tree.skills import NodeSkill


class TreeWorkflowTest(unittest.TestCase):
    def test_dispatch_records_configured_parent_and_exact_stage_task(self):
        trace = []
        call_inputs = {}

        def generate(role, task):
            call_inputs[role] = task
            return role + " result"

        specs = {
            "root": AgentSpec("root", "answer", ("child",)),
            "child": AgentSpec("child", "investigate"),
        }
        with TreeWorkflow("root", specs, generate, max_workers=1) as tree:
            tree.run("test question", on_event=trace.append)
        [dispatch] = [row for row in trace if row["event"] == "task_dispatched"]
        self.assertEqual(
            (dispatch["sender_id"], dispatch["recipient_id"], dispatch["source"]),
            ("root", "child", "configured_tree"),
        )
        self.assertEqual(dispatch["task"], {"question": "test question", "instruction": "investigate"})
        self.assertIn(dispatch["task"]["question"], call_inputs["child"])
        self.assertIn(dispatch["task"]["instruction"], call_inputs["child"])
        child_start = next(row for row in trace if row["event"] == "stage_started")
        self.assertEqual(child_start["agent_id"], "child")
        self.assertLess(trace.index(dispatch), trace.index(child_start))

    def test_stage_timeout_ignores_blocked_model_and_its_late_result(self):
        started = Event()
        release = Event()
        events = []

        def generate(system, task):
            started.set()
            release.wait(timeout=3)
            return "late answer"

        tree = TreeWorkflow("root", {"root": AgentSpec("root", "answer")}, generate,
                            stage_timeout=0.2)
        try:
            with self.assertRaises(StageTimeout) as timed_out:
                tree.run("question", on_event=events.append)
            self.assertTrue(started.is_set())
            self.assertEqual((timed_out.exception.agent_id, timed_out.exception.stage_index), ("root", 0))
            self.assertFalse(release.is_set())
        finally:
            release.set()
            tree.close()
        self.assertEqual([event["event"] for event in events], ["stage_started", "stage_timeout"])

    def test_child_requests_clarification_and_retries_only_once(self):
        agents = {
            "root": AgentSpec("parent", "answer", ("child",)),
            "child": AgentSpec("child", "investigate"),
        }
        question = '{"status":"needs_clarification","question":"Which period?"}'

        for retry_succeeds in (True, False):
            with self.subTest(retry_succeeds=retry_succeeds):
                events = []
                child_calls = []

                def generate(role, task):
                    if role == "child":
                        child_calls.append(task)
                        if "use 2024" in task and retry_succeeds:
                            return "result for 2024"
                        return question
                    if "补充任务信息" in role:
                        self.assertIn("Which period?", task)
                        return '{"status":"clarified","context":"use 2024"}'
                    self.assertIn("result for 2024", task)
                    return "final answer"

                with TreeWorkflow("root", agents, generate, max_workers=1) as tree:
                    if retry_succeeds:
                        self.assertEqual(tree.run("question", on_event=events.append), "final answer")
                    else:
                        with self.assertRaisesRegex(NeedsClarification, "Which period"):
                            tree.run("question", on_event=events.append)
                self.assertEqual(len(child_calls), 2)
                self.assertIn("use 2024", child_calls[1])
                clarification = [event for event in events if event["event"] == "clarification_provided"]
                self.assertEqual([(event["sender_id"], event["agent_id"]) for event in clarification],
                                 [("root", "child")])

    def test_main_loads_skill_using_chat_completions_tool(self):
        main_calls = []

        def respond(request, timeout):
            payload = json.loads(request.data)
            system = payload["messages"][0]["content"]
            message = {"content": "stage output"}
            if system.startswith("你是主助手 main。"):
                main_calls.append(payload)
                if len(main_calls) == 1:
                    message = {"content": None, "tool_calls": [{
                        "id": "skill-call",
                        "type": "function",
                        "function": {"name": "load_skill", "arguments": '{"name":"tree-main"}'},
                    }]}
                else:
                    message = {"content": "final answer"}
            return BytesIO(json.dumps({"choices": [{"message": message}]}).encode())

        with patch.dict("os.environ", {
            "AGENT_MODEL_BACKEND": "openai_compatible",
            "MODEL_BASE_URL": "http://127.0.0.1:8000/v1",
            "MODEL_NAME": "test-model",
            "MODEL_API_KEY": "fixture",
        }), patch("agent_harness.model.urllib.request.urlopen", side_effect=respond):
            model = Model()
            with create_question_tree(
                model.answer, max_workers=1, generate_with_skill_tool=model.answer_with_skill_tool
            ) as tree:
                self.assertEqual(tree.run("test question"), "final answer")

        first, second = main_calls
        [tool] = first["tools"]
        self.assertEqual(tool["function"]["name"], "load_skill")
        self.assertEqual(tool["function"]["parameters"]["properties"]["name"]["enum"], ["tree-main"])
        self.assertIn('调用 load_skill，参数为 {"name": "tree-main"}', first["messages"][0]["content"])
        self.assertIn("已加载 Skill：tree-main", second["messages"][0]["content"])
        self.assertIn("# Tree 节点 Skill · main", second["messages"][0]["content"])
        self.assertEqual(first["messages"][1], second["messages"][1])
        self.assertNotIn("tools", second)
        self.assertNotIn("test question", second["messages"][0]["content"])

    def test_skill_action_loads_only_own_body_for_current_run(self):
        calls = []

        def generate(system, task):
            calls.append((system, task))
            if "已加载 Skill：tree-analyst" in system:
                self.assertIn("Analyst body marker", system)
                return "analyst output"
            if "可用 Skill：tree-analyst" in system:
                self.assertNotIn("Analyst body marker", system)
                return json.dumps({"load_skill": "tree-analyst"})
            self.assertNotIn("Analyst body marker", system)
            self.assertNotIn("load_skill", task)
            return "final answer"

        with TemporaryDirectory() as directory:
            path = Path(directory) / "SKILL.md"
            path.write_text(
                "---\nname: tree-analyst\ndescription: Draft and analyze\n---\nAnalyst body marker\n",
                encoding="utf-8",
            )
            analyst = AgentSpec(
                "analyst", "summarize",
                stages=(AgentStage("draft"),),
                skill=NodeSkill.from_file("tree-analyst", path),
            )
            root = AgentSpec("root", "answer", ("analyst",))
            with TreeWorkflow("root", {"root": root, "analyst": analyst}, generate) as tree:
                self.assertEqual(tree.run("first request"), "final answer")
                self.assertEqual(tree.run("second request"), "final answer")

        for start in (0, 4):
            (initial_system, initial_task), (loaded_system, loaded_task) = calls[start:start + 2]
            self.assertIn('{"load_skill": "tree-analyst"}', initial_system)
            self.assertIn("Analyst body marker", loaded_system)
            self.assertEqual(initial_task, loaded_task)
            self.assertIn("summarize", calls[start + 2][1])
            self.assertIn("Analyst body marker", calls[start + 2][0])
            self.assertIn("analyst output", calls[start + 3][1])

    def test_node_cannot_request_another_skill(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "SKILL.md"
            path.write_text(
                "---\nname: tree-main\ndescription: Answer\n---\nMain body\n",
                encoding="utf-8",
            )
            root = AgentSpec("root", "answer", skill=NodeSkill.from_file("tree-main", path))
            generate = lambda system, task: '{"load_skill": "tree-reviewer"}'
            with TreeWorkflow("root", {"root": root}, generate) as tree:
                with self.assertRaisesRegex(RuntimeError, "only load its assigned Skill"):
                    tree.run("test question")

    def test_default_tree_sends_skill_metadata_and_main_delegation_rules(self):
        calls = []

        def generate(system, task):
            calls.append((system, task))
            return "stage output"

        nodes = ("main", "analyst", "researcher", "reviewer")
        with TemporaryDirectory() as directory:
            skills_dir = Path(directory)
            for node in nodes:
                skill_name = f"tree-{node}"
                skill_dir = skills_dir / skill_name
                skill_dir.mkdir()
                (skill_dir / "SKILL.md").write_text(
                    f"---\nname: {skill_name}\ndescription: Trigger for {node}\n"
                    "---\n\nPrivate body marker\n",
                    encoding="utf-8",
                )
            with patch("agent_tree.defaults.NODE_SKILLS_DIR", skills_dir):
                with create_question_tree(generate, max_workers=1) as tree:
                    tree.run("question marker")

        for node in nodes:
            system_prompts = [system for system, _ in calls if f"Skill：tree-{node}\n" in system]
            self.assertTrue(system_prompts, node)
            for system in system_prompts:
                self.assertIn(f"Trigger for {node}", system)
                self.assertNotIn("Private body marker", system)
                self.assertNotIn("question marker", system)
                if node == "main":
                    self.assertIn("子任务派生要求", system)
                    self.assertIn("直属子节点 analyst", system)
                else:
                    self.assertNotIn("子任务派生要求", system)
        self.assertTrue(all("question marker" in task for _, task in calls))

    def test_custom_tree_can_run_with_one_worker(self):
        agents = {
            "supervisor": AgentSpec(
                "supervisor role", "summarize", ("specialist",),
                stages=(AgentStage("outline"),),
            ),
            "specialist": AgentSpec("specialist role", "investigate"),
        }

        def generate(role, task):
            if role == "specialist role":
                return "finding"
            if "outline" in task:
                return "first-stage"
            self.assertIn("first-stage", task)
            self.assertIn("specialist：\nfinding", task)
            return "answer"

        with TreeWorkflow("supervisor", agents, generate, max_workers=1) as tree:
            self.assertEqual(tree.run("test question"), "answer")

    def test_parent_can_use_one_child_result_before_the_other_arrives(self):
        release_slow_child = Event()
        agents = {
            "root": AgentSpec(
                "root role", "finalize", ("fast", "slow"),
                stages=(AgentStage("use early result", wait_for=("fast",)),),
            ),
            "fast": AgentSpec("fast role", "investigate"),
            "slow": AgentSpec("slow role", "review"),
        }

        def generate(role, task):
            if role == "fast role":
                return "early finding"
            if role == "slow role":
                self.assertTrue(release_slow_child.wait(timeout=3))
                return "late finding"
            if "use early result" in task:
                release_slow_child.set()
                self.assertIn("early finding", task)
                self.assertNotIn("late finding", task)
                return "preliminary analysis"
            self.assertIn("preliminary analysis", task)
            self.assertIn("late finding", task)
            return "answer"

        with TreeWorkflow("root", agents, generate, max_workers=2) as tree:
            self.assertEqual(tree.run("test question"), "answer")

    def test_rejects_cycle_disconnected_from_root(self):
        agents = {
            "root": AgentSpec("root", "answer"),
            "left": AgentSpec("left", "answer", ("right",)),
            "right": AgentSpec("right", "answer", ("left",)),
        }
        with self.assertRaisesRegex(ValueError, "cycles"):
            TreeWorkflow("root", agents, lambda role, task: task)
