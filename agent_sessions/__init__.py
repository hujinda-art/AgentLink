"""Client adapter for independently running local agent sessions."""

from pathlib import Path

SESSION_SKILL_NAME = "tree-session-collaboration"
SESSION_SKILL_PATH = Path(__file__).resolve().parents[1] / ".agents" / "skills" / SESSION_SKILL_NAME / "SKILL.md"
GRAPH_SKILL_NAME = "graph-session-collaboration"
GRAPH_SKILL_PATH = SESSION_SKILL_PATH.parent.parent / GRAPH_SKILL_NAME / "SKILL.md"
HYBRID_SKILL_NAME = "hybrid-session-collaboration"
HYBRID_SKILL_PATH = SESSION_SKILL_PATH.parent.parent / HYBRID_SKILL_NAME / "SKILL.md"
