"""Read the same workspace documents used by Codex, only on collaboration turns."""

from agent_tree.skills import NodeSkill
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


def claim_skill(topology, *, wake=False):
    """Strict claims receive relevant chapters. Manual loading always returns the full text."""
    doc = load_session_skill(topology)
    body = doc["body"]
    start = body.find("## Strict 协作黑板")
    end = body.find("## 工作区协作")
    if not 0 < start < end:
        return doc
    if wake:
        selected = body.splitlines()[0] + "\n黑板提醒仅处理通知，不交付任务。\n" + body[start:end]
    else:
        # Keep local execution constraints, routing and timeout rules. Administrative
        # procedures are available on demand via the full manual-load tool.
        selected = body.split("## 判断断联、恢复与接管")[0]
        if "## 根节点管理树结构" in selected and "### 在 Codex 领取、处理和回传" in selected:
            selected = selected.split("## 根节点管理树结构")[0] + "### 在 Codex 领取、处理和回传" + selected.split("### 在 Codex 领取、处理和回传",1)[1]
    return dict(doc, body=selected.rstrip()+"\n\n此为当前回合节选。接管、恢复、改树或未覆盖的操作先用 tree_load_skill 或 load_collaboration_skill 查完整规则。遵守原任务限制，禁止越权。")
