"use strict";

// A pre-upgrade host still serves these static files, but has no inventory API.
// Remember only the referring loopback port within this tab, never a full URL.
(() => {
  if (document.querySelector('script[src="/tree-panel/instances.js"]')) return;
  const key = "tree-panel.previous-port";
  const from = document.referrer && new URL(document.referrer);
  const local = from && from.protocol === "http:" && from.hostname === "127.0.0.1";
  let port = local && from.port !== location.port ? from.port : "";
  try {
    if (port) sessionStorage.setItem(key, port);
    else port = sessionStorage.getItem(key);
  } catch { /* Navigation still works with storage disabled. */ }
  if (!port || !/^\d{1,5}$/.test(port) || Number(port) > 65535) return;
  const link = document.createElement("a");
  link.className = "top-action manage-link";
  link.textContent = "← 返回进程选择 · " + port;
  link.href = "http://127.0.0.1:" + port + "/tree-panel";
  document.querySelector("header .actions, header .tools")?.prepend(link);
})();

// Management uses a separate, page-local capability. No session tokens or private entries.
const boardPanel = (() => {
  let key = "", view = null, generation = 0, busy = false, blocked = false;
  const el = name => get("board-" + name);

  function message(text = "", error = false) {
    el("notice").hidden = !text;
    el("notice").textContent = text;
    el("notice").classList.toggle("error", error);
  }

  function memberName(id) {
    const member = currentGroup().members.find(m => m.session_id === id);
    return member ? title(memberKey(member)) + " · " + id.slice(-6) : "面板用户";
  }

  function reset(group) {
    generation++;
    if (view) {
      state.tasks = [];
      state.posts = [];
      renderTasks();
      renderGraphPosts();
      get("graph-topic").replaceChildren();
    }
    busy = false;
    key = "";
    view = null;
    el("key").value = "";
    el("state").textContent = group?.strict ? "已开启 · 未解锁" : "管理";
    el("current").textContent = "";
    el("review").replaceChildren();
    el("start").reset();
    el("admin").replaceChildren();
    el("subtree").replaceChildren();
    el("council").replaceChildren();
    el("roles").open = false;
    el("policy").open = false;
    el("console").hidden = true;
    el("console").inert = false;
    el("auth").hidden = false;
    get("board").hidden = !group;
    message();
  }

  function editor(dirty) {
    const group = currentGroup();
    get("board").hidden = !group;
    blocked = dirty || !group;
    if (!blocked && group.topology === "tree") {
      const keys = new Map(group.members.map(m => [m.session_id, memberKey(m)]));
      const links = diagramLinks();
      blocked = state.root !== keys.get(group.root_id) || state.selected.length !== keys.size ||
        group.members.some(m => !state.selected.includes(memberKey(m))) ||
        links.length !== group.links.length || group.links.some(saved => !links.some(link =>
          link.parent_id === keys.get(saved.parent_id) && link.child_id === keys.get(saved.child_id)));
    }
    if (state.stale && key) reset(group);
    if (group && blocked) message("请先保存或重新载入协作组，再更改黑板授权。");
    else if (!blocked && el("policy").inert) message();
    if (!view) el("state").textContent = group?.strict ? "已开启 · 未解锁" : "管理";
    el("policy").inert = el("review").inert = blocked;
    el("key").disabled = state.stale;
  }

  function members(container, ids, requiredId) {
    container.replaceChildren();
    for (const id of ids) {
      const field = element("label", "", "board-check");
      const box = element("input");
      box.type = "checkbox";
      box.value = id;
      box.disabled = box.checked = id === requiredId;
      field.append(box, memberName(id));
      container.append(field);
    }
  }

  function selected(container) {
    return Array.from(container.querySelectorAll("input:checked"), box => box.value);
  }

  function decisionMembers() {
    const ids = new Set();
    if (el("subtree").value) {
      ids.add(el("subtree").value);
      const group = currentGroup();
      for (const _ of group.members) {
        for (const link of group.links) if (ids.has(link.parent_id)) ids.add(link.child_id);
      }
    }
    members(el("council"), ids, el("subtree").value);
  }

  function policy() {
    const group = currentGroup();
    el("start").reset();
    el("admin").replaceChildren();
    el("subtree").replaceChildren();
    option(el("admin"), "", "仅面板用户审批");
    option(el("subtree"), "", "不开放决策区");
    for (const {session_id: id} of group.members) {
      option(el("admin"), id, memberName(id));
      option(el("subtree"), id, memberName(id));
    }
    el("roles").hidden = group.topology === "graph";
    el("peer-label").hidden = group.topology === "tree";
    el("peer").checked = view.peer_tasks ?? true;
    decisionMembers();
    const strict = view.mode === "strict";
    el("close").hidden = !strict;
    el("open").textContent = strict ? "结束当前轮并重新授权" : "开启 Strict";
    el("policy").open = !strict;
  }

  function button(text, callback, style = "outline") {
    const node = element("button", text, style);
    node.type = "button";
    node.onclick = callback;
    return node;
  }

  function control(form, label, tag, maxLength) {
    const field = element("label", label);
    const input = element(tag);
    input.required = true;
    input.maxLength = maxLength;
    field.append(input);
    form.append(field);
    return input;
  }

  function roomForm() {
    const details = element("details");
    const form = element("form");
    details.append(element("summary", "新建 L2 临时讨论区"), form);
    const purpose = control(form, "用途（参与者和审核人可见）", "input", 240);
    const list = element("div", "", "board-members");
    members(list, currentGroup().members.map(m => m.session_id));
    form.append(list);
    const minutes = control(form, "有效期（分钟）", "input", 4);
    Object.assign(minutes, {type: "number", min: "1", max: "1440", value: "30"});
    const submit = element("button", "创建讨论区", "outline");
    submit.type = "submit";
    form.append(submit);
    form.onsubmit = event => {
      event.preventDefault();
      const ids = selected(list);
      if (ids.length < 2) return message("请至少选择两名成员。", true);
      void send("create-room", {members: ids, purpose: purpose.value, ttl_seconds: 60 * Number(minutes.value)});
    };
    return details;
  }

  function roomCard(room) {
    const card = element("div", "", "board-card");
    const pending = room.state === "pending";
    const status = pending ? "待审核" : "讨论中";
    const expiry = new Date(room.expires_at * 1000).toLocaleString("zh-CN");
    card.append(element("strong", status + " · " + room.purpose),
      element("p", room.members.map(memberName).join("、")),
      element("p", "发起人 " + memberName(room.requester) + " · 授权 " + room.ttl_seconds +
        " 秒 · " + (pending ? "申请" : "讨论") + "截止 " + expiry, "muted"));
    const act = action => send("room", {room_id: room.room_id, action});
    const actions = element("div", "", "board-row");
    if (pending) actions.append(button("批准讨论", () => act("approve")), button("拒绝", () => act("deny")));
    else actions.append(button("撤销讨论区", () => act("revoke")));
    card.append(actions);
    return card;
  }

  function noticeCard(item) {
    const card = element("div", "", "board-card");
    const draft = item.scope === "proposal";
    card.append(element("strong", (draft ? "待审提案 · " : "全组公告 · ") + item.title),
      element("p", item.body, "board-text"));
    if (item.section === "expert") {
      card.append(element("p", "能力名片 · " + item.expert_id, "board-text"));
      if (draft) card.append(element("p", "批准会公开本人会话 ID 并替换旧名片。标题用逗号分隔能力标签，正文说明范围和限制。", "muted"));
    }
    if (!draft) {
      card.append(button("撤回公告", () => send("withdraw", {entry_id: item.entry_id})));
      return card;
    }
    const form = element("form");
    form.append(element("p", "请另外填写允许全组看到的内容。不要包含私密信息、文件路径或原文引用。", "muted"));
    const heading = control(form, "公开标题", "input", 96);
    const body = control(form, "公开正文", "textarea", 1200);
    const actions = element("div", "", "board-row");
    const submit = element("button", "批准并向全组公开", "primary");
    submit.type = "submit";
    actions.append(submit, button("拒绝提案", () => send("proposal", {entry_id: item.entry_id, action: "deny"})));
    form.onsubmit = event => {
      event.preventDefault();
      if (confirm("确认向本轮全组成员公开你填写的标题和正文？")) {
        void send("proposal", {entry_id: item.entry_id, action: "approve", title: heading.value, body: body.value});
      }
    };
    form.append(actions);
    card.append(form);
    return card;
  }

  function reconcile(container, items, keyName, build) {
    const remaining = new Map(Array.from(container.children, node => [node.dataset.id, node]));
    for (const row of items) {
      const id = row[keyName];
      const node = remaining.get(id);
      remaining.delete(id);
      if (node && node.dataset.state === row.state) continue;
      const card = build(row);
      card.dataset.id = id;
      if (row.state) card.dataset.state = row.state;
      if (node) node.replaceWith(card);
      else container.prepend(card);
    }
    for (const node of remaining.values()) node.remove();
  }

  function render(data, operation) {
    const rightsChanged = view && data.policy_revision !== view.policy_revision;
    const changed = !view || data.run_id !== view.run_id;
    view = data;
    if (rightsChanged && !changed) renderEditor();
    const strict = view.mode === "strict";
    el("auth").hidden = true;
    el("console").hidden = false;
    el("state").textContent = strict ? "已开启" : "未开启";
    const review = el("review");
    if (changed) {
      currentGroup().strict = strict;
      renderEditor();
      void reloadTasks().catch(error => message(error.message, true));
      policy();
      review.replaceChildren();
      if (strict) {
        const rooms = element("div"), notices = element("div");
        rooms.id = "board-rooms";
        notices.id = "board-notices";
        review.append(element("p", "讨论区只开放指定成员的交流权限，不新增拓扑边或委派权限。", "muted"),
          roomForm(), rooms, notices);
      }
    }
    if (!strict) {
      el("current").textContent = "当前组沿用原有通信方式";
      return;
    }
    const counts = view.task_counts || {};
    const stats = view.allow_status ? "运行 " + (counts.running || 0) + " · 等待 " + (counts.waiting || 0) +
      " · 完成 " + (counts.completed || 0) + " · 其他 " + (counts.other || 0) : "计数关闭";
    el("current").textContent = "本轮 " + view.run_id.slice(-6) + " · 审核人 " + memberName(view.admin_id) +
      " · L3 " + (view.council.map(memberName).join("、") || "关闭") +
      " · L4 " + stats + (view.allow_public ? " · 公告需逐条审批" : " · 公告关闭") +
      (currentGroup().graph_id ? (view.peer_tasks ? " · 平级可委派" : " · 平级仅交流") : "");
    if (operation === "create-room") review.querySelector("details").replaceWith(roomForm());
    reconcile(el("rooms"), view.rooms, "room_id", roomCard);
    reconcile(el("notices"), view.notices, "entry_id", noticeCard);
  }

  async function send(operation, fields = {}) {
    const group = currentGroup();
    if (!key || (blocked && operation !== "overview") || !group || state.stale) return;
    if (busy && (operation === "overview" || el("console").inert)) return;
    if (busy) generation++; // An explicit action supersedes a background refresh.
    const stamp = generation;
    busy = true;
    if (operation !== "overview") el("console").inert = true;
    try {
      const reply = await fetch("/tree-panel/api/board", {
        method: "POST", cache: "no-store", redirect: "error",
        headers: {"Content-Type": "application/json", "X-Board-Key": key},
        body: JSON.stringify({root_id: group.root_id, revision: group.revision,
          operation, run_id: view?.run_id, ...fields}),
      });
      const data = await reply.json();
      if (stamp !== generation) return;
      if (!reply.ok) {
        if ([401, 403].includes(reply.status)) reset(currentGroup());
        message(data.error || "黑板请求失败，请刷新。", true);
        return;
      }
      render(data, operation);
      if (operation !== "overview" || !el("notice").classList.contains("error")) message();
    } catch {
      if (stamp === generation) message("无法连接黑板服务，请检查连接后刷新。", true);
    } finally {
      if (stamp === generation) {
        busy = false;
        el("console").inert = false;
      }
    }
  }

  function refresh() {
    if (get("board").open && view) return send("overview");
  }

  function init() {
    el("key").onchange = async event => {
      const file = event.target.files[0];
      if (!file) return;
      reset(currentGroup());
      const stamp = generation;
      try {
        if (file.size > 1024) throw new Error();
        const value = (await file.text()).trim();
        if (stamp !== generation || state.stale) return;
        if (!/^[A-Za-z0-9_-]{32,}$/.test(value)) throw new Error();
        key = value;
        await send("overview");
      } catch {
        if (stamp === generation) message("无法读取管理密钥，请选择本服务的 .board.key 文件。", true);
      }
    };
    el("lock").onclick = () => {
      reset(currentGroup());
      renderEditor();
      void reloadTasks().catch(error => message(error.message, true));
    };
    el("refresh").onclick = () => { message(); void send("overview"); };
    el("subtree").onchange = decisionMembers;
    el("close").onclick = () => {
      if (confirm("结束本轮后，黑板和讨论区将停止访问，新任务恢复原有通信方式。确认结束？")) void send("close");
    };
    el("start").onsubmit = event => {
      event.preventDefault();
      if (view?.run_id && !confirm("旧黑板将停止访问，原有讨论区和公告不再可见。确认开启新一轮？")) return;
      void send("open", {admin_id: el("admin").value || null, allow_status: el("counts").checked,
        allow_public: el("public").checked, peer_tasks: el("peer").checked,
        council_root: el("subtree").value || null, council: selected(el("council"))});
    };
    window.addEventListener("pagehide", () => reset(currentGroup()));
  }

  function fetchPanel(path, options = {}) {
    const headers = {...options.headers};
    const endpoint = path.split("?")[0];
    if (view && key && (options.method === "POST" || endpoint === "tasks")) {
      headers["X-Board-Key"] = key;
    }
    return fetch("/tree-panel/api/" + path, {...options, headers, redirect: "error", cache: "no-store"});
  }

  return {init, reset, editor, refresh, fetchPanel, locked: () => !view,
    access: (a,b) => view?.routes?.find(r=>r.source===a && r.target===b)?.access,
    peerTasks: () => view?.peer_tasks ?? true, generation: () => generation};
})();
