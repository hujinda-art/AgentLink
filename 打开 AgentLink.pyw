"""Windows bootstrap for the adjacent release wheel. No client configuration is edited here."""
import os
from pathlib import Path
import subprocess
import sys
import tkinter as tk
from tkinter import messagebox, ttk

HERE = Path(__file__).resolve().parent
WHEEL = "agentlink_local-0.3.0a2-py3-none-any.whl"
APP = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "AgentLink" / "runtime"
PYTHON = APP / "Scripts" / "python.exe"
VERSION = WHEEL.split("-")[1]


def wheel():
    for item in (HERE / WHEEL, HERE / "dist" / WHEEL):
        if item.is_file():
            return item
    raise FileNotFoundError(f"找不到 {WHEEL}，请先完整解压安装包。")


def commands(install):
    if sys.version_info < (3, 10):
        raise RuntimeError("请用 Windows Python 3.10 或更高版本打开。")
    if install:
        package = wheel()
        if not PYTHON.exists():
            yield "正在创建独立环境…", [sys.executable, "-I", "-m", "venv", APP]
        yield "正在安装本地包和依赖，首次安装需要联网…", [
            PYTHON, "-I", "-m", "pip", "install", "--disable-pip-version-check", "--no-input", package]
    yield "正在打开 Harness 管理…", [PYTHON, "-I", "-m", "agentlink", "ui"]


def main():
    win = tk.Tk()
    win.title("AgentLink · 本地协作")
    win.configure(bg="#f3f5ef")
    win.resizable(False, False)
    font = "Microsoft YaHei UI"
    tk.Label(win, text="AgentLink", font=(font, 21, "bold"), fg="white", bg="#112c25",
             padx=26, pady=16, anchor="w").pack(fill="x")
    body = tk.Frame(win, bg="#f3f5ef", padx=26, pady=22)
    body.pack(fill="both")

    def label(**kwargs):
        widget = tk.Label(body, justify="left", wraplength=440, anchor="w", bg="#f3f5ef",
                          fg="#183f33", font=(font, 10), **kwargs)
        widget.pack(fill="x", pady=(0, 10))

    label(text=f"本地版本 {VERSION}　·　安装位置\n{APP}")
    label(text="在浏览器中选择 Codex、DeepSeek 或 OpenCode。启动器不会自动修改客户端配置。")
    status = tk.StringVar()
    label(textvariable=status, width=49)
    progress = ttk.Progressbar(body, mode="indeterminate")
    progress.pack(fill="x", pady=(0, 16))
    row = tk.Frame(body, bg="#f3f5ef")
    row.pack(fill="x")
    busy = False

    def up_to_date():
        return PYTHON.is_file() and (APP / "Lib/site-packages" / f"agentlink_local-{VERSION}.dist-info").exists()

    def ready(message):
        nonlocal busy
        busy = False
        progress.stop()
        launch.config(text="打开管理页" if up_to_date() else "安装并打开管理页", state="normal")
        stop.config(state="normal" if PYTHON.exists() else "disabled")
        status.set(message)

    def run(steps, stopping=False):
        nonlocal busy
        busy = True
        progress.start(12)
        launch.config(state="disabled")
        stop.config(state="disabled")

        def advance():
            try:
                text, args = next(steps)
                status.set(text)
                child = subprocess.Popen(args, cwd=HERE, creationflags=subprocess.CREATE_NO_WINDOW,
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except StopIteration:
                ready("服务已停止。" if stopping else "已打开管理页。关闭本窗口后，后台服务会继续运行。")
                return
            except (OSError, RuntimeError) as exc:
                ready(str(exc))
                return

            def poll():
                if child.poll() is None:
                    win.after(200, poll)
                elif child.returncode:
                    ready(text.rstrip("…") + "失败。请检查网络和安装权限。如旧服务仍在运行，请先停止服务再重试。")
                else:
                    advance()
            poll()
        advance()

    def launch_app():
        install = not up_to_date()
        if install and not messagebox.askokcancel("安装 AgentLink",
                f"使用本地安装包，并联网下载依赖到独立环境。\n{APP}\n\n安装后启动本机服务并打开浏览器。"):
            return
        run(commands(install))

    def stop_host():
        if messagebox.askokcancel("停止当前服务", "请确认协作任务已经结束。是否停止当前 AgentLink 服务？"):
            run(iter([("正在停止服务…", [PYTHON, "-I", "-m", "agentlink", "stop"])]), stopping=True)

    launch = tk.Button(row, command=launch_app, bg="#145844", fg="white", font=(font, 11, "bold"),
                       relief="flat", padx=18, pady=7)
    launch.pack(side="left")
    stop = tk.Button(row, text="停止服务", command=stop_host, font=(font, 10), padx=12, pady=5)
    stop.pack(side="right")
    ready("准备就绪" if up_to_date() else "首次安装需要网络连接。")
    win.protocol("WM_DELETE_WINDOW", lambda: win.bell() if busy else win.destroy())
    win.mainloop()


if __name__ == "__main__":
    main()
