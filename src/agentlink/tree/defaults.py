from pathlib import Path

from .skills import NodeSkill
from .workflow import AgentSpec, AgentStage, TreeWorkflow


NODE_SKILLS_DIR = Path(__file__).resolve().parents[1] / "tree-node-skills"


def _node_skill(agent_id):
    skill_name = f"tree-{agent_id}"
    path = NODE_SKILLS_DIR / skill_name / "SKILL.md"
    return NodeSkill.from_file(skill_name, path)


def create_question_tree(generate, *, max_workers=3, generate_with_skill_tool=None, stage_timeout=90):
    """Build the default question-answering tree with independent leaf tasks."""
    return TreeWorkflow(
        "main",
        {
            "main": AgentSpec(
                "你是主助手 main。\n\n子任务派生要求：\n"
                "在具备委托能力的阶段，将用户目标转成一个交给直属子节点 analyst 的分析任务，"
                "写清目标、约束、必要背景和预期交付。"
                "需要资料整理或约束检查时，在任务中列出，由 analyst 分派给它的直属子节点。",
                "当前处于最终回答阶段，analyst 已经完成分析。"
                "根据收到的汇总回答用户，保留影响结论的不确定性。",
                ("analyst",),
                skill=_node_skill("main"),
            ),
            "analyst": AgentSpec(
                "你是分析主管 analyst。",
                "结合资料整理结果和问题约束修订提纲，形成有依据的分析，标出尚未解决的问题。",
                ("researcher", "reviewer"),
                stages=(
                    AgentStage("起草分析提纲，列出拟回答的要点、已有假设和待确认的问题。"),
                ),
                skill=_node_skill("analyst"),
            ),
            "researcher": AgentSpec(
                "你是资料整理助手 researcher。",
                "整理回答用户问题所需的事实、概念和依据，并标出信息缺口。",
                skill=_node_skill("researcher"),
            ),
            "reviewer": AgentSpec(
                "你是审核助手 reviewer。",
                "检查用户原始问题，列出答案必须满足的约束和常见遗漏。",
                skill=_node_skill("reviewer"),
            ),
        },
        generate,
        max_workers=max_workers,
        generate_with_skill_tool=generate_with_skill_tool,
        stage_timeout=stage_timeout,
    )
