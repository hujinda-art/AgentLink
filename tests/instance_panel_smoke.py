"""Optional Edge test of a real local fleet with disposable homes and no bound clients."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent_sessions.client import SessionClient, SessionRequestError


def lifecycle(page, ports, name, url):
    def pid(service):
        return page.request.get(url(service).split("/tree-panel")[0] + "/health").json()["pid"]

    def click(operation, *answers):
        seen = []
        def answer(dialog):
            seen.append(dialog.message)
            if answers[len(seen)-1]:
                dialog.accept()
            else:
                dialog.dismiss()
        page.on("dialog", answer)
        try:
            page.locator(".process-actions summary").click()
            page.locator(f'[data-action="{operation}"]').click()
            for _ in range(80):
                if len(seen) == len(answers):
                    break
                page.wait_for_timeout(50)
            assert len(seen) == len(answers), seen
        finally:
            page.remove_listener("dialog", answer)

    def reloaded(old):
        page.wait_for_event("load", timeout=30000)
        expect(page.locator("#instance-picker")).to_have_value(name)
        assert pid(name) != old and pid("dev") == unaffected

    old, unaffected = pid(name), pid("dev")
    if name.startswith("release"):
        click("restart", True)
        reloaded(old)
        return
    api = SessionClient(ports[name])
    a, b = [api.request("", dict(label=label)) for label in ("A","B")]
    parent, child = [SessionClient(ports[name], x["token"]) for x in (a,b)]
    parent.request("/tree/create", dict(member_tokens=[b["token"]]))
    def claim(key):
        parent.request("/delegate", dict(request_id=key, child_id=b["session_id"], instruction=key))
        return child.request("/claim", {})["task"]["task_id"]
    task = claim("first")
    click("stop", True)
    status = page.locator(".instance-switch [role=status]")
    expect(status).to_contain_text("剩余 1 项")
    click("cancel")
    expect(page.locator('[data-action="cancel"]')).to_be_hidden()
    click("restart", True)
    expect(status).to_contain_text("剩余 1 项")
    assert pid(name) == old
    try:
        claim("blocked")
        raise AssertionError("new delegation while waiting")
    except SessionRequestError as error:
        assert error.status == 409
    child.request("/result", dict(task_id=task, attempt=1, stage=1, status="completed", content="ok"))
    reloaded(old)
    result = parent.request("/task-status", dict(task_id=task, acknowledge=True))
    assert result["result"]["output"] == "ok"
    old = pid(name)
    second = claim("second")
    endpoint = url(name, "/api/instances")
    generation = page.request.get(endpoint + "/status").json()["generation"]
    headers = {"Origin": url(name).split("/tree-panel")[0], "X-Tree-Panel": "instances"}
    forced = dict(name=name, generation=generation, action="force")
    assert page.request.post(endpoint, headers=headers, data=forced).status == 409
    assert page.request.post(endpoint, headers=headers, data=dict(forced, name="dev", action="stop")).status == 409
    click("force", True, False)
    page.wait_for_timeout(1200)
    assert pid(name) == old
    click("force", True, True)
    reloaded(old)
    assert page.request.post(endpoint, headers=headers, data=dict(forced, action="stop")).status == 409
    child.request("/result", dict(task_id=second, attempt=1, stage=1, status="completed", content="late"))
    assert parent.request("/task-status", dict(task_id=second, acknowledge=True))["result"]["output"] == "late"
    click("stop", True)
    page.wait_for_url(url("dev"), timeout=15000)
    assert pid("dev") == unaffected
    expect(page.locator("#instance-picker option[value=dev2]")).to_be_disabled()
    page.locator(".process-actions summary").click()
    page.locator('[data-action="start"]').click()
    page.get_by_role("button", name="启动 dev2", exact=False).click()
    page.wait_for_url(url(name), timeout=30000)
    assert parent.request("/tree")


def exercise(page, command, ports, release, root):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    picker = page.locator("#instance-picker")

    def url(name, suffix=""):
        return f"http://127.0.0.1:{ports[name]}/tree-panel{suffix}"

    def switch(name, suffix=""):
        picker.select_option(name)
        page.wait_for_url(url(name, suffix))
        expect(picker).to_have_value(name)
        assert len(page.context.pages) == 1
        assert page.title().count(f"{name} · {ports[name]}") == 1

    page.goto(url("dev", "?local=private#fragment"))
    expect(picker).to_have_value("dev")
    expect(picker.locator("option[value=dev2]")).to_be_disabled()
    command("start", "dev2")
    page.get_by_role("button", name="刷新进程状态").click()
    expect(picker.locator("option[value=dev2]")).to_be_enabled()
    page.locator("#instruction").fill("unsent")
    page.once("dialog", lambda dialog: dialog.dismiss())
    picker.select_option("dev2")
    expect(picker).to_have_value("dev")
    expect(page.locator("#instruction")).to_have_value("unsent")
    page.locator("#instruction").fill("")
    switch("dev2")
    page.locator("#board-shortcut").click()
    page.wait_for_url(url("dev2", "/blackboard"))
    switch("dev", "/blackboard")
    if release:
        switch("release")
        page.locator("a[href='/tree-panel/harness']").click()
        page.wait_for_url(url("release", "/harness"))
        switch("release2", "/harness")
        switch("dev")
    else:
        page.goto(url("dev"))
    page.set_viewport_size({"width": 375, "height": 840})
    expect(picker).to_have_value("dev")
    assert page.locator("header").evaluate("el => el.scrollWidth <= el.clientWidth")
    command("stop", "dev2")
    picker.select_option("dev2")
    expect(picker.locator("option[value=dev2]")).to_be_disabled()
    assert page.url == url("dev")
    endpoint = url("dev", "/api/instances")
    assert page.request.post(endpoint, data={"action":"create", "name":"dev3"}).status == 403
    dialog = page.locator("#instance-dialog")
    for name in (["release3", "dev3"] if release else ["dev3"]):
        page.locator(".create-instance").click()
        dialog.locator("select").select_option(name[:-1])
        expect(dialog.locator("input")).to_have_value(name)
        dialog.locator("button[type=submit]").click()
        expect(dialog).not_to_be_visible(timeout=30000)
        ports.update(json.loads((root/"data/panel-instances.json").read_text()))
        page.wait_for_url(url(name))
        expect(picker).to_have_value(name)
    page.locator(".create-instance").click()
    dialog.get_by_role("button", name="启动 dev2", exact=False).click()
    page.wait_for_url(url("dev2"), timeout=30000)
    expect(picker).to_have_value("dev2")
    assert not errors, errors
    lifecycle(page, ports, "dev2", url)
    if release:
        switch("release2")
        lifecycle(page, ports, "release2", url)
    assert not errors, errors


def main():
    python = Path(os.getenv("AGENTLINK_PYTHON") or ROOT/"AgentLink-release/.venv/Scripts/python.exe")
    with TemporaryDirectory() as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        home = root/"dist"
        home.mkdir()
        shutil.copytree(ROOT/"agent_harness", root/"agent_harness", ignore=shutil.ignore_patterns("__pycache__"))
        with ExitStack() as sockets:
            ports = {}
            for name in ("dev", "dev2", "release", "release2"):
                sock = sockets.enter_context(socket.socket())
                sock.bind(("127.0.0.1", 0))
                ports[name] = sock.getsockname()[1]
        (root/".env").write_text(f"PORT={ports['dev']}")
        (home/".env").write_text(f"AGENTLINK_PORT={ports['release']}")
        (root/"tree_instances.json").write_text(json.dumps({k:v for k,v in ports.items() if k.endswith("2")}))
        env = dict(os.environ, PYTHONPATH=str(ROOT), AGENTLINK_HOME=str(home), AGENT_MODEL_BACKEND="demo",
                   AGENTLINK_PYTHON=str(python.resolve()), PYTHONUTF8="1")

        def command(action, *names):
            subprocess.run([sys.executable, "-m", "agent_harness.instances", action, *names],
                           cwd=root, env=env, check=True)

        names = ["dev", "release", "release2"] if python.is_file() else ["dev"]
        def stop():
            path = root/"data/panel-instances.json"
            local = json.loads(path.read_text()) if path.exists() else {}
            command("stop", *names, "dev2", *local)
        cleanup.callback(stop)
        command("start", *names)
        with sync_playwright() as p:
            edge = Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")
            browser = p.chromium.launch(executable_path=str(edge) if edge.is_file() else None, headless=True)
            try:
                page = browser.new_page()
                page.set_default_timeout(7000)
                exercise(page, command, ports, python.is_file(), root)
            finally:
                browser.close()
        print("Panel switching passed for", *names, "dev2")


if __name__ == "__main__":
    main()
