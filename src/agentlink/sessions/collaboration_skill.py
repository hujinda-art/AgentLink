"""Read the same workspace documents used by Codex, only on collaboration turns."""

from agentlink.tree.skills import NodeSkill
from . import HYBRID_SKILL_NAME, HYBRID_SKILL_PATH, GRAPH_SKILL_NAME, GRAPH_SKILL_PATH, SESSION_SKILL_NAME, SESSION_SKILL_PATH


def load_session_skill(topology):
    if topology == "tree":
        name, path = SESSION_SKILL_NAME, SESSION_SKILL_PATH
    elif topology == "hybrid":
        name, path = HYBRID_SKILL_NAME, HYBRID_SKILL_PATH
    elif topology == "graph":
        name, path = GRAPH_SKILL_NAME, GRAPH_SKILL_PATH
    else:
        raise ValueError("未知协作拓扑")
    try:
        skill = NodeSkill.from_file(name, path)
        return {"name": name, "description": skill.description, "body": skill.load()}
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取 {name}，请检查共享 SKILL.md 的文件和格式") from exc
