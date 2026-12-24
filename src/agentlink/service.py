"""Lifecycle of one local host per profile. Never signal a PID from disk."""
import hashlib
import json
import logging
import os
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
from importlib.metadata import version
from logging.handlers import RotatingFileHandler

from .host.config import HOME, ENV_PATH, database, port

STATE = HOME / "runtime.json"
LOG = HOME / "logs" / "agentlink.log"
LOCK = HOME / "host.lock"


class Busy(RuntimeError):
    pass


@contextmanager
def exclusive(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Busy(f"已有进程持有锁 {path}") from exc
        yield  # Closing the file releases the OS lock even on abnormal exit.


def locked():
    if not LOCK.exists():
        return False
    try:
        with exclusive(LOCK):
            return False
    except Busy:
        return True


def initialize():
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    LOG.parent.mkdir(mode=0o700, exist_ok=True)
    try:
        with ENV_PATH.open("x", encoding="utf-8") as config:
            config.write("# AgentLink\nAGENTLINK_PORT=18765\nAGENT_DB_PATH=data/harness.db\n"
                         "AGENT_MODEL_BACKEND=demo\n")
    except FileExistsError:
        pass


def logging_setup():
    handler = RotatingFileHandler(LOG, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")


def read_state():
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
        if (isinstance(state, dict) and state.get("service") == "agentlink"
                and isinstance(state.get("profile"), str) and isinstance(state.get("version"), str)
                and type(state.get("pid")) is int and type(state.get("port")) is int and 0 < state["port"] <= 65535
                and isinstance(state.get("instance"), str) and len(state["instance"]) == 32
                and all(c in "0123456789abcdef" for c in state["instance"])):
            return state
    except (FileNotFoundError, ValueError):
        pass
    return None


def live():
    state = read_state()
    if not state or not locked():
        return None
    http = HTTPConnection("127.0.0.1", state["port"], timeout=0.8)
    try:
        http.request("GET", "/health")
        reply = http.getresponse()
        data = json.loads(reply.read(4096))
        if reply.status == 200 and data == state:
            return state
    except (OSError, ValueError, HTTPException):
        pass
    finally:
        http.close()
    return None


def profile_key():
    return hashlib.sha256(str(database()).encode()).hexdigest()[:20]


def discover_port():
    state = live()
    if not state:
        raise OSError("未找到当前配置的 AgentLink 服务，请先运行 agentlink start")
    if state["profile"] != profile_key():
        raise OSError("数据库配置已改变，请先运行 agentlink restart")
    return state["port"]


@contextmanager
def advertise(server):
    instance = secrets.token_hex(16)
    state = {"service": "agentlink", "profile": profile_key(), "instance": instance, "pid": os.getpid(),
             "port": server.server_port, "version": version("agentlink-local")}
    server.health = state
    marker = server.stop_file = HOME / f"stop-{instance}"
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(state), encoding="utf-8")
    temp.replace(STATE)
    logging.info("Started PID %s on loopback port %s", os.getpid(), server.server_port)
    try:
        yield
    finally:
        STATE.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        logging.info("Stopping host")


def describe(state):
    return (f"AgentLink {state['version']}  PID {state['pid']}  "
            f"http://127.0.0.1:{state['port']}/tree-panel")


def start(requested=None):
    state = live()
    if state:
        if state["profile"] != profile_key():
            raise Busy("数据库配置已改变，请使用 restart")
        if requested and requested != state["port"]:
            raise Busy("服务正在其他端口运行，请使用 restart --port")
        return state
    initialize()
    python = sys.executable
    if os.name == "nt" and os.path.basename(python).lower() == "pythonw.exe":
        python = os.path.join(os.path.dirname(python), "python.exe")
    args = [python, "-m", "agentlink", "serve"]
    if requested is not None:
        args.extend(["--port", str(requested)])
    opts = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
            if os.name == "nt" else {"start_new_session": True})
    with open(os.devnull, "wb") as sink:
        child = subprocess.Popen(args, cwd=HOME, env={**os.environ, "AGENTLINK_HOME": str(HOME)},
                                 stdin=subprocess.DEVNULL, stdout=sink, stderr=sink, **opts)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        state = live()
        if state:
            return state
        if child.poll() is not None and not locked():
            break
        time.sleep(0.1)
    raise RuntimeError(f"启动未确认，请运行 agentlink doctor 并检查 {LOG}")


def stop():
    state = live()
    if not state:
        if locked():
            raise Busy("宿主锁仍在使用，无法确认实例身份，未发送停止请求")
        return None
    marker = HOME / ("stop-" + state["instance"])
    # On Windows the profile and frozen executable can stay open after the
    # file lock is released. Wait on this specific process, never signal it.
    handle = None
    if os.name == "nt":
        import _winapi
        try:
            handle = _winapi.OpenProcess(0x00100000, False, state["pid"])  # SYNCHRONIZE
        except (OSError, OverflowError):
            pass
    try:
        return _wait_for_stop(state, marker, handle)
    finally:
        if handle is not None:
            _winapi.CloseHandle(handle)


def _wait_for_stop(state, marker, handle):
    marker.touch()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        current = read_state()
        if not locked() or (current and current["instance"] != state["instance"]):
            marker.unlink(missing_ok=True)
            if handle is not None:
                import _winapi
                if _winapi.WaitForSingleObject(handle, 5000) == _winapi.WAIT_TIMEOUT:
                    raise RuntimeError("宿主已释放锁，但尚未完全退出，请稍后重试")
            return state
        time.sleep(0.1)
    raise RuntimeError("停止请求已发出，宿主尚未退出，请查看日志")
