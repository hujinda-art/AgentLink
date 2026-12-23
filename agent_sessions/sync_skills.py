"""Keep Codex's self-contained topology documents aligned with the unified skill."""
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]/".agents"/"skills"


def sync(check=False):
    common=(ROOT/"agent-collaboration"/"SKILL.md").read_text(encoding="utf8")
    shared=common[common.index("## Strict 协作黑板"):common.index("## 任务执行")]
    for name in ("tree","hybrid","graph"):
        path=ROOT/(name+"-session-collaboration")/"SKILL.md"
        current=path.read_text(encoding="utf8")
        revised=current[:current.index("## Strict 协作黑板")]+shared+current[current.index("## 工作区协作"):]
        if revised!=current:
            if check:
                raise ValueError(f"请执行 python -m agent_sessions.sync_skills 更新 {name}")
            path.write_text(revised,encoding="utf8")


if __name__=="__main__":
    sync()
