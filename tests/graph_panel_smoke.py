"""Optional browser check: python tests/graph_panel_smoke.py (Playwright + Chromium or Edge)."""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_harness.core import Harness, Store
from agent_harness.server import HarnessHTTPServer
from test_codex_panel import FixtureCodex


class FixtureModel:
    backend = "fixture"

    def answer(self, *_):
        raise AssertionError("The panel must never use a live model")


def exercise(page, server, exchange):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("dialog", lambda dialog: dialog.accept())
    page.goto(f"http://127.0.0.1:{server.server_port}/tree-panel", wait_until="networkidle")

    def field(name):
        return page.locator("#" + name)

    field("adapter-settings").locator("summary").click()
    field("adapter-file").set_input_files({
        "name": "adapter.json", "mimeType": "application/json",
        "buffer": b'{"id":"lab-editor","name":"Lab Editor","version":"1.0.0","transport":"http",'
                  b'"protocol_versions":["1.0"],"skill_mode":"dynamic",'
                  b'"capabilities":{"session_discovery":true,"skill_loading":true}}',
    })
    expect(field("adapter-list")).to_contain_text("Lab Editor")
    field("adapter-settings").locator("summary").click()
    field("mode-graph").click()
    field("open-history").click()
    expect(field("history-harness").locator('option[value="alap:lab-editor"]')).to_have_count(1)
    entries = field("history-results").locator("button")
    expect(entries).to_have_count(3)
    for index in range(3):
        entries.nth(index).click()
    page.get_by_text("完成", exact=True).click()
    checks = field("threads").locator("input")
    expect(checks).to_have_count(3)
    source = page.locator(".session-source").first
    expect(source.locator(".source-count")).to_have_text("3")
    source.locator("summary").click()
    expect(checks.first).to_be_hidden()
    source.locator("summary").click()
    expect(checks.first).to_be_visible()
    for index in range(3):
        checks.nth(index).check()
    lines = field("tree").locator("line")
    expect(lines).to_have_count(3)
    nodes = field("tree").locator(".peer-node")
    nodes.nth(2).click()
    nodes.nth(1).click()
    expect(lines).to_have_count(2)
    expect(field("layout")).to_have_value("custom")
    before = nodes.nth(1).bounding_box()
    page.mouse.move(before["x"] + 14, before["y"] + 12)
    page.mouse.down()
    page.mouse.move(before["x"] - 82, before["y"], steps=6)
    page.mouse.up()
    expect(lines).to_have_count(2)
    field("graph-admin").select_option("B")
    field("save-group").click()
    expect(field("graph-send")).to_be_visible()
    page.reload(wait_until="networkidle")
    expect(lines).to_have_count(2)
    expect(field("graph-admin")).to_have_value("B")
    assert abs(nodes.nth(1).bounding_box()["x"] - before["x"]) > 65

    field("layout").select_option("ring")
    expect(field("dispatch")).to_be_hidden()
    field("reload-group").click()
    expect(field("layout")).to_have_value("custom")
    field("sender").select_option(index=2)
    expect(field("destination").locator("option")).to_have_count(1)
    field("graph-budgets").locator("summary").click()
    field("stage-budget").fill("210")
    field("task-budget").fill("550")
    field("workspace-files").locator("summary").click()
    field("write-files").fill("src/alpha.py\nsrc/beta.py")
    field("read-files").fill("settings.json")
    field("instruction").fill("并发审阅")
    field("send-task").click()
    expect(field("tasks")).to_contain_text("排队中")
    with exchange._connect() as db:
        tokens = dict(db.execute("SELECT thread_id,token FROM codex_tree_sessions"))
    exchange.node_control(tokens["A"], "suspend", "usage_limit_exceeded")
    expect(field("recovery")).to_contain_text("额度耗尽")
    field("recovery").get_by_role("button", name="恢复节点").click()
    expect(field("recovery")).to_be_empty()
    task = exchange.claim(tokens["A"])
    assert task["write_files"] == ["src/alpha.py", "src/beta.py"]
    assert task["read_files"] == ["settings.json"]
    expect(field("tasks")).to_contain_text("src/alpha.py")
    assert 205 < task["stage_remaining_seconds"] <= 210
    assert 540 < task["remaining_seconds"] <= 550
    field("operation").select_option("broadcast")
    field("graph-topic").select_option(task["topic_id"])
    field("instruction").fill("通知测试")
    field("send-task").click()
    expect(field("notice")).to_contain_text("1 个收件箱")
    field("graph-activity").locator("summary").click()
    expect(field("graph-posts")).to_contain_text("已入队")
    updates = exchange.read_task_updates(tokens["A"], task["task_id"])
    assert updates["updates"][0]["content"]["text"] == "通知测试"
    real_clock = exchange._clock
    exchange._clock = lambda: real_clock() + 211
    page.evaluate("reloadTasks()")
    expect(field("tasks")).to_contain_text("软超时")
    field("tasks").get_by_role("button", name="从现在起再给 120 秒").click()
    expect(field("tasks")).to_contain_text("执行中")
    exchange.result(tokens["A"], task["task_id"], 1, "needs_clarification", "需要检查哪一版？")
    page.evaluate("reloadTasks()")
    page.get_by_label("补充任务信息").fill("检查第二版")
    page.get_by_text("回复澄清", exact=True).click()
    expect(field("tasks")).to_contain_text("排队中")
    clarified = exchange.claim(tokens["A"])
    assert clarified["clarification"] == "检查第二版"
    exchange.result(tokens["A"], task["task_id"], 2, "completed", "复核完成")
    page.evaluate("reloadTasks()")
    expect(field("tasks")).to_contain_text("复核完成")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.body.scrollWidth") == 390
    page.set_viewport_size({"width": 1366, "height": 930})
    exchange.configure_graph(tokens["B"], "ring", [], 1)
    expect(field("reload-group")).to_be_visible(timeout=7000)
    expect(field("dispatch")).to_be_hidden()
    field("reload-group").click()
    expect(lines).to_have_count(3)
    field("mode-tree").click()
    field("root").select_option("B")
    field("save-group").click()
    expect(field("notice")).to_contain_text("已保存")
    page.reload(wait_until="networkidle")
    expect(field("root")).to_have_value("B")
    expect(field("tree").locator(".tree-node")).to_have_count(3)
    field("unlink").click()
    expect(field("groups")).to_contain_text("还没有保存")
    assert not errors, errors


def main():
    with TemporaryDirectory() as tmp:
        harness = Harness(Store(Path(tmp) / "test.db"), FixtureModel())
        rpc = FixtureCodex(harness.sessions)
        rpc.close = lambda: None
        with HarnessHTTPServer(("127.0.0.1", 0), harness, codex_rpc=rpc) as server:
            names = {"A": "代码实现与接口审查", "B": "实验数据复核", "C": "技术报告写作"}
            server.panel._threads.update({k: {"title": v, "cwd": tmp} for k, v in names.items()})
            server.panel.history = lambda *_: {"sessions": [
                {"native_session_id": key, "thread_id": key, "title": name, "workspace": tmp}
                for key, name in names.items()], "next_cursor": None}
            server.panel.session_titles = lambda *_: names
            server.panel.external_sessions = lambda: []
            server.panel.dsh_desktop_sessions = lambda _: []
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with sync_playwright() as p:
                    edge = Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")
                    browser = p.chromium.launch(executable_path=str(edge) if edge.is_file() else None, headless=True)
                    page = browser.new_page(viewport={"width": 1366, "height": 930})
                    page.set_default_timeout(5000)
                    try:
                        exercise(page, server, harness.sessions)
                    finally:
                        browser.close()
            finally:
                server.shutdown()
                thread.join()
                harness.close()
    print("Graph panel smoke test passed")


if __name__ == "__main__":
    main()
