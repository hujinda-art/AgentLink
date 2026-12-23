import http.client
import msvcrt
import os
import subprocess
import sys
import time
from ipaddress import ip_address
from pathlib import Path

from .config import load_env


PANEL_PATH = "/tree-panel"
PANEL_TITLE = "<title>Tree 协作面板</title>".encode("utf-8")
LOG_PATH = Path("data/tree-launch.log")


def panel_ready(host, port):
    """Return None while a listener has not answered the probe."""
    connection = http.client.HTTPConnection(host, port, timeout=3)
    try:
        connection.request("GET", PANEL_PATH)
        with connection.getresponse() as response:
            if response.status == 200 and PANEL_TITLE in response.read(4096):
                return True
    except ConnectionRefusedError:
        return False
    except TimeoutError:
        return None
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeError(f"Cannot verify the Tree panel at {host}:{port} ({exc}).") from exc
    finally:
        connection.close()
    raise RuntimeError(f"Port {port} responded without the Tree panel. Check HOST and PORT.")


def ensure_panel(host, port, environment=None):
    ready = panel_ready(host, port)
    if ready:
        return
    server = None
    if ready is False:
        with LOG_PATH.open("ab") as log:
            server = subprocess.Popen(
                [sys.executable, "-m", "agent_harness.server"],
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )

    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if panel_ready(host, port):
            return
        if server is not None and server.poll() is not None:
            raise RuntimeError(f"Tree exited during startup. See {LOG_PATH.resolve()}")
        time.sleep(0.2)
    if server is not None:
        raise RuntimeError(f"Tree startup timed out. See {LOG_PATH.resolve()}")
    raise RuntimeError(f"The Tree panel at {host}:{port} did not respond. Check HOST and PORT.")


def main():
    try:
        environment = os.environ.copy()
        load_env()
        host = os.getenv("HOST", "127.0.0.1")
        if host in ("", "0.0.0.0"):
            host = "127.0.0.1"
        if host.lower() != "localhost" and not ip_address(host).is_loopback:
            raise ValueError("The Tree panel needs a loopback HOST or a wildcard listener.")
        port = int(os.getenv("PORT", "8000"))
        if not 1 <= port <= 65535:
            raise ValueError("PORT must be between 1 and 65535.")
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.with_suffix(".lock").open("a+b") as lock:
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            ensure_panel(host, port, environment)
        address = f"[{host}]" if ":" in host else host
        os.startfile(f"http://{address}:{port}{PANEL_PATH}")
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Tree launcher: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
