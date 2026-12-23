"""Start, inspect or stop independent local communication hosts."""
import argparse
import http.client
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import webbrowser

from .profiles import ROOT, exclusive, profiles


def inspect_service(p, *, timeout=4):
    # Windows loopback refusals may take over two seconds on an unused port.
    if os.name == "nt":
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
            try:
                probe.bind(("127.0.0.1",p.port))
            except OSError:
                pass
            else:
                return None
    conn = http.client.HTTPConnection("127.0.0.1", p.port, timeout=timeout)
    try:
        conn.request("GET", "/health")
        with conn.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f"{p.port} 被其他服务占用")
            data = json.loads(response.read(16384))
    except ConnectionRefusedError:
        return None
    finally:
        conn.close()
    if not isinstance(data,dict):
        raise RuntimeError("非预期的服务响应")
    if p.name=="dev" and data.get("status")=="ok" and "model_backend" in data and "instance" not in data:
        # Original dev server has no nonce. It can be opened but never stopped by this launcher.
        return {"legacy":True}
    record = p.home/"runtime.json" if p.release else p.database.with_name(p.database.name+".runtime.json")
    runtime = json.loads(record.read_text(encoding="utf-8"))
    if (not isinstance(runtime, dict) or not re.fullmatch("[0-9a-f]{32}",str(data.get("instance")))
            or runtime.get("port") != p.port or runtime.get("instance") != data["instance"]
            or (data.get("service")!="agentlink" if p.release else data.get("tree_service")!=p.name)):
        raise RuntimeError(f"{p.port} 与 {p.name} 的实例记录不符")
    return data


def launch(p, *, environment=None, release_root=None):
    env = dict(os.environ if environment is None else environment)
    dev_python = env.get("TREE_DEV_PYTHON", sys.executable)
    base = release_root or profiles()["release"].home
    env.update(TREE_DEV_PYTHON=dev_python, AGENTLINK_HOME=str(base))
    if p.release:
        default = ROOT/"AgentLink-release/.venv/Scripts/python.exe"
        python = env.get("AGENTLINK_PYTHON") or (str(default) if default.is_file() else sys.executable)
        env.update(AGENTLINK_HOME=str(p.home),AGENT_DB_PATH=str(p.database),
                   AGENTLINK_PORT=str(p.port),PYTHONDONTWRITEBYTECODE="1")
        # The child has its own AGENTLINK_HOME. Keep the inventory rooted at the original one.
        env["TREE_RELEASE_ROOT"] = str(base)
        command = [python, "-B", "-m", "agent_harness.release_panel", str(p.port)]
    else:
        env.update(TREE_INSTANCE=p.name,PORT=str(p.port),HOST="127.0.0.1",AGENT_DB_PATH=str(p.database))
        command = [dev_python,"-m","agent_harness.server"]
    log = p.home/"data/tree-launch.log"
    log.parent.mkdir(parents=True,exist_ok=True)
    with log.open("ab") as out:
        return subprocess.Popen(command,cwd=ROOT,env=env,
                                stdin=subprocess.DEVNULL,stdout=out,stderr=subprocess.STDOUT,
                                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),
                                start_new_session=os.name!="nt")


def manage(p, action, **launch_options):
    if action=="status":
        return inspect_service(p)
    with exclusive(p.home/"data/tree-control.lock"):
        state = inspect_service(p)
        if action=="stop":
            if not state:
                return None
            if state.get("legacy"):
                raise RuntimeError("旧版默认进程不支持安全停止，请从原启动入口关闭")
            directory = p.home if p.release else p.database.parent
            (directory/("stop-"+state["instance"])).touch()
            child = None
        elif state:
            return state
        else:
            child = launch(p, **launch_options)
        limit = time.monotonic()+25
        while time.monotonic()<limit:
            time.sleep(.2)
            if child is not None and child.poll() is not None:
                raise RuntimeError(f"启动失败，请查看 {p.home/'data/tree-launch.log'}")
            try:
                state = inspect_service(p)
            except (FileNotFoundError,ConnectionResetError,http.client.RemoteDisconnected):
                continue
            if bool(state)==(action=="start"):
                return state
        raise RuntimeError(f"{action} 超时，未强制终止任何进程")


def has_switch(profile):
    """A running host may predate navigation or have been started outside this launcher."""
    conn = http.client.HTTPConnection("127.0.0.1", profile.port, timeout=1)
    try:
        conn.request("GET", "/tree-panel")
        with conn.getresponse() as response:
            return response.status == 200 and b"/tree-panel/instances.js" in response.read(262144)
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["start","status","stop"])
    parser.add_argument("names",nargs="*")
    parser.add_argument("--open",action="store_true")
    args = parser.parse_args()
    try:
        options = profiles()
    except (OSError,ValueError) as exc:
        parser.error(str(exc))
    names = args.names or (list(options) if args.action=="status" else [])
    if not names or not set(names)<=options.keys():
        parser.error("请明确指定实例，可选 "+", ".join(options))
    failed = False
    panels = []
    for name in dict.fromkeys(names):
        profile = options[name]
        try:
            state = manage(profile,args.action)
            label = "stopped" if not state else f"PID {state.get('pid','legacy')}"
            print(f"{name}  {label}  {profile.url}/tree-panel")
            if state and args.open:
                panels.append(profile)
        except (RuntimeError,OSError,ValueError,subprocess.SubprocessError,http.client.HTTPException) as exc:
            print(f"{name}: {exc}",file=sys.stderr)
            failed = True
    if panels:
        first = panels[0]
        if len(panels) > 1:
            first = next((p for p in panels if has_switch(p)), first)
        webbrowser.open_new_tab(first.url + "/tree-panel")
    return int(failed)


if __name__=="__main__":
    raise SystemExit(main())
