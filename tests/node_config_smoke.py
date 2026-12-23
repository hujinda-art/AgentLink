"""Optional Playwright check. Run from the workspace with dev, agentlink or AgentLink-release."""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

base = Path(__file__).resolve().parents[1]
version = sys.argv[1] if len(sys.argv) > 1 else "dev"
if version == "dev":
    sys.path.insert(0, str(base))
    from agent_harness.server import HarnessHTTPServer, board_operator_key
    from agent_harness.core import Harness, Store
else:
    assert version in ("agentlink", "AgentLink-release")
    sys.path[:0] = [str(base / version / "src"), str(base / version / "tests")]
    from agentlink.host.server import HarnessHTTPServer
    from agentlink.host.core import Harness, Store
from test_codex_panel import FixtureCodex


class LocalModel:
    backend = "fixture"

    def answer(self, *_):
        raise AssertionError("unexpected model call")


def exercise(page, url, group, keyfile):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.set_default_timeout(6000)
    page.goto(url, wait_until="networkidle")
    pick = page.locator("#node-member")
    prompt = page.locator("#node-prompt")
    status = page.locator("#node-status")
    child = group["members"][1]["session_id"]

    endpoint = url + "/api/node-config"
    params = dict(action="read", root_id=group["root_id"], revision=group["revision"], session_id=child)
    headers = {"X-AgentLink-Panel": "1", "Origin": url.split("/tree-panel")[0]}
    assert page.request.post(endpoint, data=params).status == 403
    assert page.request.post(endpoint, data=params, headers=headers | {"Origin":"http://example.org"}).status == 403
    if keyfile:
        assert page.request.post(endpoint, data=params, headers=headers).status == 403

    def edit():
        page.locator("#open-node-config").click()
        if keyfile:
            expect(page.locator("#node-dialog")).not_to_be_visible()
            page.locator("#board-key").set_input_files(str(keyfile))
            expect(page.locator("#board-state")).to_have_text("已开启")
            page.locator("#open-node-config").click()
        expect(pick).to_be_enabled()
        expect(pick.locator("option")).to_have_count(2)
        pick.select_option(child)
        expect(prompt).to_be_enabled()

    edit()
    page.locator("#node-role").fill("复核员")
    prompt.fill("请核对原始数据。\n输出差异。")
    page.locator("#node-save").click()
    expect(status).to_contain_text("已保存")
    assert "请核对原始数据" not in page.request.get(url + "/api/groups").text()
    pick.select_option(group["root_id"])
    expect(prompt).to_have_value("")
    page.locator("#node-close").click()
    page.reload(wait_until="networkidle")
    page.set_viewport_size({"width": 390, "height": 800})
    edit()
    expect(prompt).to_have_value("请核对原始数据。\n输出差异。")
    assert page.locator("#node-dialog").evaluate("e => e.scrollWidth <= e.clientWidth")
    page.locator("#node-clear").click()
    page.locator("#node-save").click()
    expect(status).to_contain_text("已清空")
    page.locator("#node-close").click()
    expect(page.locator("#node-dialog")).not_to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "mobile overflow"
    assert not errors, errors


def main():
    with TemporaryDirectory() as tmp:
        database = Path(tmp) / "test.db"
        harness = Harness(Store(database), LocalModel())
        rpc = FixtureCodex(harness.sessions)
        rpc.close = lambda: None
        with HarnessHTTPServer(("127.0.0.1", 0), harness, codex_rpc=rpc) as server:
            names = {"A": "架构设计", "B": "数据复核"}
            server.panel._threads.update({k: {"title": v, "cwd": tmp} for k, v in names.items()})
            server.panel.session_titles = lambda *_: names
            server.panel.external_sessions = lambda: []
            server.panel.dsh_desktop_sessions = lambda _: []
            group = server.panel.save_group({"root_thread":"A","threads":["A","B"],"template":"star"})
            keyfile = None
            if version == "dev":
                server.board_key = board_operator_key(database)
                keyfile = database.with_suffix(".board.key")
                harness.sessions.board.operator(group["root_id"], group["revision"], "open")
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with sync_playwright() as p:
                    edge = Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")
                    browser = p.chromium.launch(executable_path=str(edge) if edge.is_file() else None, headless=True)
                    try:
                        exercise(browser.new_page(), f"http://127.0.0.1:{server.server_port}/tree-panel", group, keyfile)
                    finally:
                        browser.close()
            finally:
                server.shutdown()
                thread.join()
                harness.close()
    print(version, "panel role smoke passed")


if __name__ == "__main__":
    main()
