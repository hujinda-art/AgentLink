import json
from dataclasses import dataclass
from pathlib import Path


def _read_metadata(file, path):
    if file.readline().strip() != "---":
        raise ValueError(f"{path}: missing Skill frontmatter")
    metadata = {}
    for line in file:
        if line.strip() == "---":
            return metadata
        key, separator, value = line.strip().partition(":")
        if separator:
            metadata[key] = value.strip()
    raise ValueError(f"{path}: unclosed Skill frontmatter")


@dataclass(frozen=True)
class NodeSkill:
    name: str
    description: str
    path: Path

    @classmethod
    def from_file(cls, expected_name, path):
        with path.open(encoding="utf-8-sig") as file:
            metadata = _read_metadata(file, path)
        description = metadata.get("description")
        if metadata.get("name") != expected_name or not description:
            raise ValueError(f"{path}: expected name {expected_name} and a non-empty description")
        return cls(expected_name, description, path)

    def discovery_prompt(self, *, native_tool=False):
        if native_tool:
            args = json.dumps({"name": self.name})
            action = f"调用 load_skill，参数为 {args}。"
        else:
            request = json.dumps({"load_skill": self.name})
            action = f"仅返回 JSON 动作 {request}。"
        return (
            f"可用 Skill：{self.name}\n{self.description}\n\n"
            "当前可用操作：load_skill（读取本节点的 Skill 正文）。\n"
            f"当本次任务符合上述使用时机且正文尚未加载时，{action}"
            "加载后，运行时会把正文加入系统提示词，并再次提供同一个阶段的任务。"
            "若无需加载 Skill，直接完成本次阶段任务。当前阶段的任务依赖由调度器管理。"
        )

    def load(self):
        with self.path.open(encoding="utf-8-sig") as file:
            metadata = _read_metadata(file, self.path)
            body = file.read().strip()
        if metadata.get("name") != self.name or not body:
            raise ValueError(f"{self.path}: expected Skill {self.name} with a Markdown body")
        return body


def skill_request(output):
    """Recognize the reserved JSON action without changing ordinary text results."""
    if not output.lstrip().startswith("{"):
        return None
    try:
        action = json.loads(output)
    except ValueError:
        return None
    if not isinstance(action, dict) or "load_skill" not in action:
        return None
    name = action["load_skill"]
    if action.keys() != {"load_skill"} or not isinstance(name, str) or not name:
        raise RuntimeError("Invalid load_skill action")
    return name
