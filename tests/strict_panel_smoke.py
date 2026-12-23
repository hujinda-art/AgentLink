"""Optional local browser check of the Strict operator console. No live models."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from graph_panel_smoke import FixtureCodex, FixtureModel, Harness, HarnessHTTPServer, Store
from agent_harness.server import board_operator_key


def exercise(page, server, host, keyfile):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("dialog", lambda dialog: dialog.accept())
    group = server.panel.save_group({"root_thread": "A", "threads": ["A", "B", "C"], "template": "star"})
    with host._connect() as db:
        tokens = dict(db.execute("SELECT thread_id,token FROM codex_tree_sessions"))
    page.goto(f"http://127.0.0.1:{server.server_port}/tree-panel", wait_until="networkidle")
    expect(page.locator("#auto, #auto-hint, .automation")).to_have_count(0)
    board = page.locator("#board")
    field = lambda name: page.locator("#board-" + name)
    board.locator("summary").first.click()
    field("key").set_input_files(str(keyfile))
    expect(field("state")).to_have_text("未开启")
    field("admin").select_option(group["root_id"])
    field("counts").check()
    field("public").check()
    field("roles").locator("summary").click()
    field("subtree").select_option(group["root_id"])
    expect(field("council").locator("input")).to_have_count(3)
    field("council").locator("input").nth(1).check()
    field("open").click()
    expect(field("state")).to_have_text("已开启")
    a, b, c = [host.board.agent(tokens[k], "overview", {}) for k in "ABC"]
    run = {"run_id": a["run_id"]}
    origin = f"http://127.0.0.1:{server.server_port}/tree-panel/api/"
    key = {"X-Board-Key": server.board_key}
    gate = {"operation": "overview", "root_id": group["root_id"], "revision": group["revision"]}
    for headers in ({}, {"X-Board-Key": "invalid"}, {"Authorization": "Bearer " + tokens["A"]}):
        assert page.request.post(origin + "board", data=gate, headers=headers).status == 403
    assert page.request.post(origin + "board", data=gate, headers=key).ok
    assert page.request.post(origin + "enable", data={**gate, "enabled": True}).status == 403
    wrong = {"root_id": group["root_id"], "revision": group["revision"], "instruction": "privileged",
             "child_id": c["session_id"], "request_id": "denied"}
    assert page.request.post(origin + "tasks", data=wrong).status == 403
    host.delegate(tokens["A"], c["session_id"], "private-job")
    task = host.claim(tokens["C"])
    host.result(tokens["C"], task["task_id"], 1, "completed", "private-result", stage=1)
    expect(page.locator("#tasks")).to_contain_text("private-result")
    params = "?root_id=" + group["root_id"]
    def check_hidden():
        for path, text in [("tasks", "private-result")]:
            assert text not in page.request.get(origin + path + params).text()
            assert text in page.request.get(origin + path + params, headers=key).text()
        assert page.request.post(origin + "ack", data={**gate, "task_id": task["task_id"]}).status == 403
    check_hidden()
    assert a["can_review_rooms"] and a["can_decide"] and b["can_decide"] and not c["can_decide"]
    assert c["allow_public"] and c["task_counts"] == {}
    host.board.agent(tokens["B"], "publish", {**run, "request_id": "draft", "section": "knowledge",
        "scope": "proposal", "title": "<b>提案</b>", "body": "</textarea>私有原文"})
    field("refresh").click()
    notices = field("notices")
    expect(notices.locator("strong")).to_contain_text("<b>提案</b>")
    expect(notices.locator("b")).to_have_count(0)
    expect(notices.locator(".board-text")).to_have_text("</textarea>私有原文")
    expect(notices.locator("textarea")).to_be_empty()
    notices.get_by_label("公开标题").fill("全组提示")
    notices.get_by_label("公开正文").fill("数据已经核对")
    host.board.agent(tokens["B"], "request-room", {**run, "request_id": "room",
        "members": [c["session_id"]], "purpose": "讨论新方法", "ttl_seconds": 400})
    field("refresh").click()
    field("rooms").get_by_role("button", name="批准讨论").click()
    expect(field("rooms")).to_contain_text("讨论中")
    expect(notices.locator("textarea")).to_have_value("数据已经核对")
    notices.get_by_role("button", name="批准并向全组公开").click()
    expect(notices).to_contain_text("全组公告")
    [item] = host.board.agent(tokens["C"], "search", {**run, "scope": "public"})["items"]
    entry = host.board.agent(tokens["C"], "read", {**run, "entry_id": item["entry_id"]})
    assert entry["body"] == "数据已经核对" and entry["level"] == 4
    host.board.agent(tokens["A"], "request-change", {**run, "target_id": b["session_id"], "kind": "read",
        "request_id": "policy", "purpose": "仅读取数据"})
    host.board.agent(tokens["B"], "publish", {**run, "scope":"private", "section":"knowledge",
        "title":"hidden-subject", "body":"hidden-body", "request_id":"private"})
    dash = page.context.browser.new_page()
    dash.set_default_timeout(6500)
    dash.on("pageerror", lambda exc: errors.append(str(exc)))
    dash.on("dialog", lambda dialog: dialog.accept())
    dash.goto(f"http://127.0.0.1:{server.server_port}/tree-panel/blackboard", wait_until="networkidle")
    dash.locator("#key").set_input_files(str(keyfile))
    expect(dash.locator("#public")).to_contain_text("数据已经核对")
    expect(dash.locator("#rooms")).to_contain_text("讨论新方法")
    expect(dash.locator("#queue")).to_contain_text("仅读取数据")
    assert "hidden-subject" not in dash.content() and "private-result" not in dash.content()
    dash.locator("#queue").get_by_role("button", name="批准").click()
    expect(dash.locator("#matrix .read")).to_have_count(1)
    expect(dash.locator("#audit")).to_contain_text("批准变更")
    for width in (375,1366):
        dash.set_viewport_size({"width": width, "height": 900})
        assert dash.evaluate("document.body.scrollWidth <= window.innerWidth")
    dash.locator("#matrix .read").click()
    dash.get_by_role("button", name="关闭唤醒").click()
    expect(dash.locator("#audit")).to_contain_text("关闭唤醒")
    assert b["session_id"] in host.board.agent(tokens["A"],"overview",{})["muted_targets"]
    dash.locator("#matrix .read").click()
    dash.get_by_role("button", name="允许唤醒").click()
    expect(dash.locator("#audit")).to_contain_text("允许唤醒")
    assert not host.board.agent(tokens["A"],"overview",{})["muted_targets"]
    dash.locator("#matrix .read").click()
    dash.get_by_label("方向权限").select_option("exchange")
    dash.get_by_role("button", name="保存权限").click()
    expect(dash.locator("#matrix .read")).to_have_count(0)
    dash.locator("#levels").get_by_role("button", name="移出", exact=False).click()
    expect(dash.locator("#levels").get_by_role("button", name="移出", exact=False)).to_have_count(0)
    for label in ("管理员审核公告", "匿名提问与求助", "区域问题调度"):
        row = dash.locator("#levels article").filter(has_text=label)
        row.get_by_role("button",name="开启",exact=True).click()
        expect(row).to_contain_text(label+" · 开启")
    dash.get_by_label("选择成员", exact=True).select_option(c["session_id"])
    dash.get_by_label("业务角色", exact=True).fill("调度员")
    dash.get_by_role("button",name="保存核验角色").click()
    expect(dash.locator("#audit")).to_contain_text("核验业务角色")
    post=host.board.agent(tokens["B"], "request-help", {**run, "request_id":"ask", "section":"question",
        "title":"匿名核验", "body":"可公开的问题", "tags":["api"]})
    dash.locator("#refresh").click()
    expect(dash.locator("#public")).to_contain_text("匿名核验")
    host.board.agent(tokens["C"],"respond-help",{**run,"request_id":"reply","action":"answer",
                     "entry_id":post["entry_id"],"answer":"已匿名核实"})
    dash.locator("#refresh").click()
    expect(dash.locator("#public")).to_contain_text("已匿名核实")
    dash.get_by_label("区域保密等级").select_option("2")
    dash.get_by_placeholder("区域名称").fill("共享核验区")
    dash.locator(".region-choice").nth(0).locator("input").last.check()
    dash.locator(".region-choice").nth(1).locator("input").first.check()
    dash.get_by_role("button", name="创建区域").click()
    expect(dash.locator("#levels")).to_contain_text("共享核验区 · 高保密")
    dash.get_by_role("button", name="关闭区域并撤权").click()
    expect(dash.locator("#levels")).not_to_contain_text("共享核验区")
    assert not host.board.agent(tokens["B"], "overview", {})["can_decide"]
    dash.locator("#lock").click()
    expect(dash.locator("#matrix")).to_be_empty()
    assert "数据已经核对" not in dash.content()
    dash.close()
    notices.get_by_role("button", name="撤回公告").click()
    expect(notices).to_be_empty()
    field("rooms").get_by_role("button", name="撤销讨论区").click()
    expect(field("rooms")).to_be_empty()
    details = field("review").locator("details")
    details.locator("summary").click()
    details.get_by_label("用途", exact=False).fill("用户开设测试")
    details.locator("input[type=checkbox]").nth(1).check()
    details.locator("input[type=checkbox]").nth(2).check()
    details.get_by_role("button", name="创建讨论区").click()
    expect(field("rooms")).to_contain_text("用户开设测试")
    [room] = host.board.agent(tokens["C"], "overview", {})["rooms"]
    assert room["state"] == "approved" and room["requester"] == "operator"
    assert group["root_id"] not in room["members"]
    for width in (375, 1366):
        page.set_viewport_size({"width": width, "height": 880})
        assert board.evaluate("element => element.scrollWidth <= element.clientWidth")
    field("lock").click()
    expect(field("console")).to_be_hidden()
    expect(page.locator("#tasks")).not_to_contain_text("private-result")
    expect(page.locator("#dispatch")).to_be_hidden()
    expect(field("review")).to_be_empty()
    assert server.board_key not in page.evaluate("() => JSON.stringify([localStorage, sessionStorage])")
    field("key").set_input_files(str(keyfile))
    expect(field("state")).to_have_text("已开启")
    field("policy").locator("summary").first.click()
    field("close").click()
    expect(field("state")).to_have_text("未开启")
    assert host.board.agent(tokens["B"], "overview", {}) == {"mode": "off"}
    check_hidden()

    # The same operator UI must work on a mixed topology and after a root-id change.
    hybrid = server.panel.save_group({"group_id": group["root_id"], "revision": group["revision"],
        "topology": "hybrid", "template": "custom", "threads": ["A", "B", "C"],
        "links": [{"parent_id": "A", "child_id": "B"}], "edges": [{"source_id": "B", "target_id": "C"}]})
    page.reload(wait_until="networkidle")
    board.locator("summary").first.click()
    field("key").set_input_files(str(keyfile))
    expect(field("state")).to_have_text("未开启")
    field("peer").uncheck()
    field("counts").check()
    field("public").check()
    field("open").click()
    expect(field("state")).to_have_text("已开启")
    page.locator("#sender").select_option(b["session_id"])
    expect(page.locator("#destination option")).to_have_count(0)
    expect(page.locator("#operation option[value=broadcast]")).to_be_disabled()
    page.locator("#operation").select_option("message")
    expect(page.locator("#destination option")).to_have_count(2)
    previous = host.board.agent(tokens["C"], "overview", {})
    assert previous["workspace_id"] == a["workspace_id"] and previous["run_id"] != a["run_id"]
    saved = server.panel.save_group({"group_id": group["root_id"], "revision": hybrid["revision"],
        "topology": "graph", "template": "mesh", "threads": ["B", "C"]}, operator=True)
    assert saved["root_id"] == b["session_id"] and saved["strict"]
    assert host.board.agent(tokens["A"], "overview", {})["mode"] == "off"
    next_run = host.board.agent(tokens["C"], "overview", {})
    assert next_run["mode"] == "strict" and not next_run["allow_public"] and not next_run["allow_status"]
    assert not next_run["peer_tasks"]
    assert next_run["workspace_id"] == previous["workspace_id"]
    assert next_run["run_id"] == previous["run_id"]
    assert next_run["policy_revision"] > previous["policy_revision"]
    page.reload(wait_until="networkidle")
    expect(field("state")).to_have_text("已开启 · 未解锁")
    board.locator("summary").first.click()
    field("key").set_input_files(str(keyfile))
    expect(field("state")).to_have_text("已开启")
    field("policy").locator("summary").first.click()
    expect(field("roles")).to_be_hidden()
    assert not errors, errors


def main():
    with TemporaryDirectory() as tmp:
        database = Path(tmp) / "test.db"
        harness = Harness(Store(database), FixtureModel())
        rpc = FixtureCodex(harness.sessions)
        rpc.close = lambda: None
        with HarnessHTTPServer(("127.0.0.1", 0), harness, codex_rpc=rpc) as server:
            server.board_key = board_operator_key(database)
            names = {"A": "架构设计", "B": "数据复核", "C": "技术报告写作"}
            server.panel._threads.update({k: {"title": v, "cwd": tmp} for k, v in names.items()})
            server.panel.session_titles = lambda *_: names
            server.panel.external_sessions = lambda: []
            server.panel.dsh_desktop_sessions = lambda _: []
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with sync_playwright() as p:
                    edge = Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")
                    browser = p.chromium.launch(executable_path=str(edge) if edge.is_file() else None, headless=True)
                    try:
                        page = browser.new_page(viewport={"width": 1366, "height": 930})
                        page.set_default_timeout(6000)
                        exercise(page, server, harness.sessions, database.with_suffix(".board.key"))
                    finally:
                        browser.close()
            finally:
                server.shutdown()
                thread.join()
                harness.close()
    print("Strict panel smoke test passed")


if __name__ == "__main__":
    main()
