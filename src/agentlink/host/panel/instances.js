"use strict";

(() => {
  const header = document.querySelector("body > header");
  if (!header) return;
  const bar = document.createElement("div");
  bar.className = "instance-switch";
  bar.innerHTML = `<label for="instance-picker">进程</label>
    <select id="instance-picker" aria-label="切换通信进程" disabled></select>
    <button type="button" title="刷新进程状态" aria-label="刷新进程状态">↻</button>
    <button type="button" class="create-instance" hidden>＋ 新建进程</button>
    <details class="process-actions" hidden>
      <summary>进程管理</summary><div class="process-menu">
      <button type="button" data-action="start">启动</button>
      <button type="button" data-action="stop">停止</button>
      <button type="button" data-action="restart">重启</button>
      <button type="button" data-action="force">强制重启</button>
      <button type="button" data-action="cancel" hidden>取消等待</button>
    </div></details>
    <span role="status"></span>`;
  header.firstElementChild.after(bar);
  const create = bar.querySelector(".create-instance");
  const dialog = document.createElement("dialog");
  dialog.id = "instance-dialog";
  dialog.setAttribute("aria-labelledby", "instance-heading");
  dialog.innerHTML = `<form>
    <h2 id="instance-heading">新建通信进程</h2>
    <p>自动分配本机端口，使用独立的会话绑定和任务队列。创建后进入新面板。</p>
    <label>版本<select name="edition"><option value="release">发行版</option><option value="dev">开发版</option></select></label>
    <label>进程名称<input name="instance" autocomplete="off" required spellcheck="false"></label>
    <small>保留版本前缀，后接 1 至 24 个小写字母、数字、短横线或下划线。</small>
    <div class="instance-offline"></div>
    <p role="status"></p>
    <footer><button type="button">取消</button><button type="submit">创建并进入</button></footer>
  </form>`;
  document.body.append(dialog);
  const form = dialog.querySelector("form");
  const edition = form.elements.edition;
  const name = form.elements.instance;
  const progress = form.querySelector("[role=status]");
  const offline = form.querySelector(".instance-offline");
  let starting = false, devError = "";
  const picker = bar.querySelector("select");
  const button = bar.querySelector("button");
  const notice = bar.querySelector("[role=status]");
  const endpoint = "/tree-panel/api/instances";
  const actions = bar.querySelector(".process-actions");
  const action = id => actions.querySelector('[data-action="' + id + '"]');
  document.addEventListener("click", event => {
    if (!actions.contains(event.target)) actions.open = false;
  });
  actions.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      actions.open = false;
      actions.querySelector("summary").focus();
    }
  });
  let generation, pending, timer, failures = 0;
  let current = "";
  let entries = [];
  const fallback = () => new Option("本机 · " + location.port, "");
  picker.add(fallback());

  function render(data) {
    create.hidden = !data.can_create;
    current = data.current || "";
    entries = data.instances;
    devError = data.dev_error || "";
    const labels = {current: "", online: " · 在线", offline: " · 离线", unverified: " · 未确认"};
    picker.replaceChildren();
    if (!current) picker.add(fallback());
    for (const item of entries) {
      const version = item.release ? "发行版" : "开发版";
      const label = version + " " + item.name + " · " + item.port + labels[item.status];
      const option = new Option(label, item.name);
      option.disabled = !["online", "current"].includes(item.status);
      picker.add(option);
    }
    picker.value = current;
    actions.hidden = !current || !data.control;
    action("start").disabled = !entries.some(item => item.status === "offline");
    if (data.control) updateControl(data.control);
    if (entries.some(item => item.name === current && item.release) && !document.title.startsWith(current + " · ")) {
      document.title = current + " · " + location.port + " | " + document.title;
    }
  }

  function updateControl(info) {
    clearTimeout(timer);
    if (generation && info.generation !== generation) {
      location.reload();
      return;
    }
    generation = info.generation;
    pending = info.pending;
    action("cancel").hidden = !pending || info.closing || pending === "force";
    action("stop").disabled = action("restart").disabled = Boolean(pending);
    action("force").disabled = info.closing || pending === "force";
    if (!pending) return;
    const verb = pending === "stop" ? "停止" : "重启";
    notice.textContent = info.closing || pending === "force" ? current + " 正在" + verb + "…" :
      current + " 等待任务完成后" + verb + (info.remaining == null ? "，正在检查…" : "，剩余 " + info.remaining + " 项");
    timer = setTimeout(checkControl, 800);
  }

  async function checkControl() {
    try {
      const response = await fetch(endpoint + "/status", {cache:"no-store"});
      if (!response.ok) throw Error();
      const info = await response.json();
      failures = 0;
      if (!info.pending) notice.textContent = "";
      updateControl(info);
    } catch {
      failures++;
      if (pending === "stop" && failures >= 2) {
        const other = entries.find(item => item.status === "online");
        if (other) location.assign("http://127.0.0.1:" + other.port + "/tree-panel");
        else notice.textContent = "当前服务已断开。请重新运行 agentlink ui 或打开启动器。";
      } else if (failures < 30) {
        notice.textContent = "等待重新连接 " + current + "…";
        timer = setTimeout(checkControl, 1000);
      } else {
        notice.textContent = "未能重新连接，请检查启动日志并刷新页面。";
      }
    }
  }

  async function sendControl(operation, confirmation) {
    const response = await fetch(endpoint, {
      method: "POST", redirect: "error",
      headers: {"Content-Type": "application/json", "X-Tree-Panel": "instances"},
      body: JSON.stringify({action: operation, name: current, generation, confirmation}),
    });
    const data = await response.json();
    if (!response.ok) throw Error(data.error || "操作未确认，请刷新");
    return data;
  }

  actions.onclick = async event => {
    const operation = event.target.dataset.action;
    if (!operation) return;
    actions.open = false;
    if (operation === "start") {
      openDialog(true);
      return;
    }
    if (operation !== "cancel" && !canLeave()) return;
    const target = current + " · " + location.port;
    if (operation === "stop" && !confirm("任务完成后停止 " + target + "？若没有其他在线进程，需用启动脚本重新打开面板。")) return;
    if (operation === "restart" && !confirm("等待当前任务完成后重启 " + target + "？等待期间暂停新委托。")) return;
    try {
      let token;
      if (operation === "force") {
        if (!confirm("强制重启 " + target + " 将跳过任务等待。继续吗？")) return;
        token = (await sendControl("prepare-force")).confirmation;
        if (!confirm("再次确认：立即强制重启 " + target + "？进行中的任务可能中断，未提交的结果可能丢失。")) return;
      }
      const info = await sendControl(operation, token);
      if (operation === "cancel") await refresh();
      else updateControl(info);
    } catch (error) { notice.textContent = error.message; }
  };

  async function refresh(target) {
    if (button.disabled) return;
    picker.disabled = button.disabled = create.disabled = true;
    notice.textContent = "";
    try {
      const response = await fetch(endpoint, {cache: "no-store"});
      if (!response.ok) throw Error();
      render(await response.json());
      if (!target) return;
      const next = entries.find(item => item.name === target.name && item.port === target.port);
      if (next?.status !== "online") {
        notice.textContent = "目标进程已不可用，请刷新";
        return;
      }
      const path = location.pathname;
      const keepPage = next.release && path === "/tree-panel/harness";
      location.assign("http://127.0.0.1:" + next.port + (keepPage ? path : "/tree-panel"));
    } catch {
      notice.textContent = "无法确认进程状态，请刷新";
    } finally {
      picker.disabled = !entries.length;
      button.disabled = create.disabled = false;
    }
  }

  function suggest() {
    let number = 2;
    while (entries.some(item => item.name === edition.value + number)) number++;
    name.value = edition.value + number;
    const reason = edition.value === "dev" ? devError : "";
    progress.textContent = reason;
    form.querySelector("button[type=submit]").disabled = Boolean(reason);
  }
  function showOffline() {
    offline.replaceChildren();
    for (const item of entries.filter(item => item.status === "offline")) {
      if (!offline.childElementCount) offline.append(dialog.classList.contains("start-only")
        ? "选择要启动的离线进程，启动后将进入对应面板。" : "也可启动已登记的离线进程");
      const start = document.createElement("button");
      start.type = "button";
      start.textContent = "启动 " + item.name + " · " + item.port;
      start.onclick = () => launch("start", item.name);
      offline.append(start);
    }
  }
  async function launch(action, id) {
    if (starting || (action === "create" && edition.value === "dev" && devError)) return;
    if (action === "create" && (!id.startsWith(edition.value) ||
        !/^[a-z0-9_-]{1,24}$/.test(id.slice(edition.value.length)))) {
      progress.textContent = "名称需以 " + edition.value + " 开头，请检查后缀。";
      return;
    }
    starting = true;
    for (const control of form.elements) control.disabled = true;
    progress.textContent = "正在启动 " + id + "…";
    try {
      const response = await fetch(endpoint, {
        method: "POST", redirect: "error",
        headers: {"Content-Type": "application/json", "X-Tree-Panel": "instances"},
        body: JSON.stringify({action, name: id}),
      });
      const target = await response.json();
      if (!response.ok) throw Error(target.error || "启动失败");
      dialog.close();
      await refresh(target);
    } catch (error) {
      progress.textContent = error.message;
      await refresh();
      showOffline();
    } finally {
      starting = false;
      for (const control of form.elements) control.disabled = false;
      if (edition.value === "dev" && devError) form.querySelector("button[type=submit]").disabled = true;
    }
  }
  function openDialog(startOnly) {
    if (!canLeave()) return;
    dialog.classList.toggle("start-only", startOnly);
    form.querySelector("h2").textContent = startOnly ? "启动已登记的进程" : "新建通信进程";
    edition.value = "release";
    suggest();
    showOffline();
    dialog.showModal();
  }
  create.onclick = () => openDialog(false);
  edition.onchange = suggest;
  form.onsubmit = event => { event.preventDefault(); void launch("create", name.value.trim()); };
  form.querySelector("footer button").onclick = () => dialog.close();
  dialog.oncancel = event => { if (starting) event.preventDefault(); };
  function canLeave() {
    const draft = document.getElementById("instruction");
    if (!draft || typeof currentGroup !== "function") return true;
    if (state.busy) {
      notice.textContent = "正在提交操作，请稍后切换";
      return false;
    }
    const group = currentGroup();
    const changed = !group ? state.selected.length > 0 : graphChanged(group) ||
      group.members.length !== state.selected.length ||
      group.members.some(member => !state.selected.includes(memberKey(member))) ||
      (!group.graph_id && (state.layout !== group.template ||
        state.desktopRoot !== Boolean(group.desktop_root) ||
        state.desktopChildren !== Boolean(group.desktop_children) ||
        group.links.some(link => {
          const key = id => memberKey(group.members.find(member => member.session_id === id));
          return state.layout === "custom" && state.links.get(key(link.child_id)) !== key(link.parent_id);
        })));
    return !(changed || draft.value.trim()) || confirm("切换进程会放弃未保存的绑定修改和未发送的任务内容，继续吗？");
  }

  picker.addEventListener("change", () => {
    const target = entries.find(item => item.name === picker.value);
    picker.value = current;
    if (target?.status !== "online" || !canLeave()) return;
    void refresh(target);
  });
  button.addEventListener("click", () => refresh());
  window.addEventListener("pageshow", event => { if (event.persisted) void refresh(); });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && !dialog.open) void refresh();
  });
  void refresh();
})();
