"""Shared fixed-port inventory for launchers and all desktop adapters."""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Profile:
    name: str
    port: int
    home: Path
    database: Path

    @property
    def release(self):
        return self.name.startswith("release")

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def adapter(self, kind):
        return dict(id=self.name, baseUrl=self.url,
                    stateDirectory=(self.home / "data" / ("tree-node-"+kind)).as_posix())


def _setting(root, key, fallback):
    env = root / ".env"
    if env.is_file():
        for line in reversed(env.read_text(encoding="utf-8-sig").splitlines()):
            field, sep, value = line.partition("=")
            if sep and field.strip() == key:
                return re.split(r"\s+#", value.strip(), maxsplit=1)[0].strip("'\"")
    return fallback


def _distinct(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("实例名称不能重复")
    return result


def panel_ports(root=ROOT):
    path = root / "data/panel-instances.json"
    if not path.exists():
        return {}
    ports = json.loads(path.read_text(encoding="utf8"), object_pairs_hook=_distinct)
    if not isinstance(ports, dict) or any(
        not re.fullmatch(r"(dev|release)[a-z0-9_-]{1,24}", name)
        or type(port) is not int or not 1024 <= port <= 65535
        for name, port in ports.items()
    ):
        raise ValueError("网页进程清单无效")
    return ports


def profiles(root=ROOT, release=None, *, include_panel=True):
    root = root.resolve()
    release = Path(release or os.getenv("AGENTLINK_HOME") or Path.home()/".agentlink").expanduser().resolve()
    items = {}
    for name, home, key, default in (("dev",root,"PORT",8000), ("release",release,"AGENTLINK_PORT",18765)):
        port = int(_setting(home,key,default))
        db = (home/_setting(home,"AGENT_DB_PATH","data/harness.db")).resolve()
        items[name] = Profile(name,port,home,db)
    manifest = root/"tree_instances.json"
    extra = json.loads(manifest.read_text(encoding="utf-8-sig"),object_pairs_hook=_distinct) if manifest.exists() else {}
    if not isinstance(extra,dict):
        raise ValueError("tree_instances.json 应为实例名到固定端口的映射")
    if include_panel:
        local = panel_ports(root)
        if local.keys() & extra.keys():
            raise ValueError("网页进程与固定实例重名")
        extra.update(local)
        # Standalone releases own their port inside the same instance home.
        shared = release / "data/release-instances.json"
        if shared.exists():
            entries = json.loads(shared.read_text(encoding="utf8"), object_pairs_hook=_distinct)
            if not isinstance(entries, dict) or any(
                not re.fullmatch(r"release[a-z0-9_-]{1,24}", k)
                or type(v) is not int or not 1024 <= v <= 65535 for k, v in entries.items()
            ):
                raise ValueError("发行版进程清单无效")
            extra.update(entries)
    for name, port in extra.items():
        if not re.fullmatch(r"(dev|release)[a-z0-9_-]{1,24}",name):
            raise ValueError("附加实例名应以 dev 或 release 开头，后接小写字母、数字、下划线或短横线")
        base = release if name.startswith("release") else root
        home = (base/"data/instances"/name).resolve()
        if not home.is_relative_to(base):
            raise ValueError("实例目录超出服务目录")
        items[name] = Profile(name,port,home,(home/"data/harness.db").resolve())
    for p in items.values():
        if type(p.port) is not int or not 1 <= p.port <= 65535:
            raise ValueError(f"{p.name} 端口无效")
    for attr in ("port","home","database"):
        if len({getattr(p,attr) for p in items.values()}) != len(items):
            raise ValueError("各服务的端口、状态目录和数据库必须独立")
    return items


@contextmanager
def exclusive(path):
    """Same OS locking convention as AgentLink. Process exit releases the lock."""
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(handle,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"已有进程占用 {path}，请使用独立实例") from exc
        yield
