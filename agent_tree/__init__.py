"""In-process agent collaboration with a host-provided model callable."""

from .defaults import create_question_tree
from .execution import NeedsClarification, StageTimeout
from .workflow import AgentSpec, AgentStage, TreeWorkflow

__all__ = ["AgentSpec", "AgentStage", "NeedsClarification", "StageTimeout", "TreeWorkflow", "create_question_tree"]
