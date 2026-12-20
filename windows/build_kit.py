"""Generate the offline development kit from a fixed allowlist."""
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

root = Path(__file__).resolve().parents[1]
pkg = root / "src/agentlink"
docs = root / "docs/alap-v1"


def build(target):
    files = {"LICENSE": root / "LICENSE", "START-HERE.md": docs / "START-HERE.md",
             "reference/server.py": pkg / "host/server.py",
             "reference/tree_task_tools.mjs": pkg / "host/tree_task_tools.mjs",
             "reference/test_adapter_protocol.py": root / "tests/test_adapter_protocol.py"}
    for name in ("README.md", "mcode/adapter.json", "adapter.example.json", "connect.example.json",
                 "Manifest.schema.json", "Connect.schema.json", "NativeSession.schema.json", "Event.schema.json"):
        files["alap-v1/" + name] = docs / name
    for kind in ("tree", "graph", "hybrid"):
        name = f"skills/{kind}-session-collaboration/SKILL.md"
        files[name] = pkg / name
    with ZipFile(target, "w") as archive:
        for name, path in files.items():
            data = path.read_text(encoding="utf-8-sig").encode("utf-8")
            archive.writestr(ZipInfo("AgentLink-Adapter-Kit/" + name), data, ZIP_DEFLATED)


if __name__ == "__main__":
    build(pkg / "host/adapter-kit.zip")
