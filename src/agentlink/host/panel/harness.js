"use strict";

const byId = id => document.getElementById(id);
const descriptions = {
  codex: [">_", "注册桌面 MCP，安装 Tree、Graph 和 Hybrid 三份 Skill。"],
  dsh: ["DS", "安装 DeepSeek 桌面插件，通过原会话领取任务并读取共享 Skill。"],
  opencode: ["OC", "注册 OpenCode 目录插件，接收协作请求并回传执行结果。"],
};
const modes = {
  install: ["接入与更新", "可选一个或多个客户端。已停用的组件会重新启用，未检测到的可以提前配置。"],
  disable: ["停用", "移除受管的工具或插件注册，保留 Skill、安装记录及原配置备份。可在「接入与更新」中重新启用。"],
  uninstall: ["卸载", "撤销受管接入，恢复安装前的配置。原有插件可能重新生效，协作组和会话数据不会删除。"],
};
let rows = [], mode = "install", busy = false, pending = null;
const selected = () => Array.from(byId("cards").querySelectorAll("input:checked"), input => input.value);
const eligible = row => row.status !== "error" && (mode === "install" ||
  (row.managed && (mode === "uninstall" || row.status !== "disabled")));
const suggested = () => rows.filter(row => eligible(row) && (row.detected || row.managed));
function node(tag, value, css) {
  const item = document.createElement(tag);
  if (value) item.textContent = value;
  if (css) item.className = css;
  return item;
}
function message(value = "", error = false) {
  byId("message").textContent = value;
  byId("message").hidden = !value;
  byId("message").classList.toggle("error", error);
}
function controls() {
  const ids = selected();
  byId("count").textContent = ids.length ? "已选择 " + ids.length + " 个客户端" : "未选择客户端";
  byId("preview").disabled = busy || !ids.length;
  byId("select").textContent = ids.length ? "清空选择" : mode === "install" ? "选择已检测项" : "全选可用项";
  byId("select").disabled = busy || (!ids.length && !suggested().length);
  for (const id of ["refresh", "finish", "leave"]) byId(id).disabled = busy;
  for (const button of document.querySelectorAll("[data-action]")) {
    button.disabled = busy;
    button.setAttribute("aria-pressed", String(button.dataset.action === mode));
  }
  byId("cards").inert = busy;
  byId("commit").disabled = busy || !pending || (pending.replace && !byId("replace").checked);
  byId("cancel").disabled = busy;
}
function render() {
  byId("help").textContent = modes[mode][1];
  byId("cards").replaceChildren();
  for (const row of rows) {
    const [mark, info] = descriptions[row.id];
    const card = node("article", "", "client");
    const label = node("label");
    const top = node("div", "", "client-head");
    const check = node("input");
    check.type = "checkbox";
    check.setAttribute("aria-label", row.name);
    check.value = row.id;
    check.disabled = !eligible(row);
    check.onchange = controls;
    top.append(node("span", mark, "symbol " + row.id), check);
    label.append(top, node("strong", row.name), node("p", info));
    const status = node("div", "", "client-status");
    status.append(node("span", row.status === "external" ? "已有同名配置" : row.label, "badge " + row.status),
      node("span", row.managed ? "AgentLink 管理" : row.status === "external" ? "未接管" : ""));
    const more = node("details");
    more.append(node("summary", "配置位置"), node("p", row.config));
    card.append(label, status);
    if (row.detail) card.append(node("p", row.detail, "problem"));
    const pulse = row.adapter_recent ? "近 20 秒收到适配器信号" : "近 20 秒未收到适配器信号";
    const signal = node("div", "", "runtime");
    signal.append(node("b", pulse), node("p", "在线会话 " + row.online + " 个"));
    if (row.adapter_recent) signal.classList.add("live");
    if (row.status === "ready" && !row.adapter_recent)
      signal.append(node("p", "请重启客户端并打开工作区，再重新检测。"));
    if (row.status === "disabled" && row.adapter_recent)
      signal.append(node("p", "重启客户端后停用生效。"));
    card.append(signal, more);
    if (row.status === "update" || row.status === "disabled") {
      const fix = node("button", row.status === "disabled" ? "重新启用" : "修复接入", "outline");
      fix.onclick = () => run(async () => {
        mode = "install";
        render();
        for (const box of byId("cards").querySelectorAll("input")) box.checked = box.value === row.id;
        await preview();
      });
      card.append(fix);
    }
    byId("cards").append(card);
  }
  controls();
}
async function request(body) {
  const result = await fetch("/tree-panel/api/harness", body ? {
    method: "POST", headers: {"Content-Type":"application/json", "X-AgentLink-Panel":"1"}, body: JSON.stringify(body),
  } : {cache: "no-store"});
  const data = await result.json();
  if (!result.ok) throw new Error(data.error || "请重新检测配置");
  return data;
}
async function run(fn) {
  if (busy) return;
  busy = true;
  message();
  controls();
  try { await fn(); }
  catch (e) { message(e.message, true); }
  finally { busy = false; controls(); }
}
async function refresh() {
  const data = await request();
  rows = data.clients;
  byId("title").textContent = data.first_run ? "欢迎使用 AgentLink" : "Harness 管理";
  byId("leave").textContent = data.first_run ? "跳过配置" : "返回协作面板";
  byId("finish").textContent = data.first_run ? "完成引导，进入协作面板 →" : "进入协作面板 →";
  render();
}
async function preview() {
  const clients = selected();
  const options = {clients, action: mode, replace:false};
  let plan;
  try { plan = await request(options); }
  catch (error) {
    if (mode !== "install" || !error.message.includes("--replace")) throw error;
    options.replace = true;
    plan = await request(options);
  }
  if (!plan.changes.length) return message("所选配置已符合要求，无需更改。");
  pending = {...options, confirmation:plan.confirmation};
  byId("review-title").textContent = "确认" + modes[mode][0];
  byId("targets").textContent = rows.filter(row => clients.includes(row.id)).map(row => row.name).join(" · ");
  byId("warning").hidden = !options.replace;
  byId("warning").textContent = "存在同名配置。接管后，原接入将被替换，卸载时可以恢复。";
  byId("consent").hidden = !options.replace;
  byId("replace").checked = false;
  byId("files").replaceChildren(...plan.changes.map(change => {
    const li = node("li");
    li.append(node("b", change.action), node("span", change.path));
    return li;
  }));
  byId("backup").hidden = mode !== "install";
  byId("review").showModal();
}
byId("commit").onclick = () => run(async () => {
  const names = byId("targets").textContent;
  const installing = pending.action === "install";
  try { await request(pending); }
  finally { byId("review").close(); pending = null; }
  await refresh();
  message("已保存 " + names + " 的配置。请在任务结束后重启这些客户端。" +
    (installing ? "打开工作区后点击「重新检测」，确认适配器信号。" : "旧进程的信号最多保留 20 秒。"));
});
byId("review").oncancel = event => { if (busy) event.preventDefault(); };
byId("cancel").onclick = () => byId("review").close();
byId("replace").onchange = controls;
byId("select").onclick = () => {
  const ids = selected().length ? [] : suggested().map(row => row.id);
  for (const box of byId("cards").querySelectorAll("input")) box.checked = ids.includes(box.value);
  controls();
};
for (const button of document.querySelectorAll("[data-action]")) button.onclick = () => {
  if (mode !== button.dataset.action) { mode = button.dataset.action; message(); render(); }
};
byId("finish").onclick = byId("leave").onclick = () => run(async () => {
  await request({action:"finish_setup"});
  location.assign("/tree-panel");
});
byId("preview").onclick = () => run(preview);
byId("refresh").onclick = () => { run(refresh); probe(); };
run(refresh);

const adapterNote = (text, error = false) => {
  byId("adapter-note").textContent = text;
  byId("adapter-note").classList.toggle("problem", error);
};
async function adapters(body) {
  const res = await fetch("/tree-panel/api/adapters", body ? {
    method:"POST", headers:{"Content-Type":"application/json","X-AgentLink-Panel":"1"},
    body:JSON.stringify(body)
  } : {cache:"no-store"});
  const result = await res.json();
  if (!res.ok) throw new Error(result.error || "适配器请求失败");
  return result;
}
async function probe(notice = "") {
  const button = byId("probe");
  button.disabled = true;
  try {
    const {manifests, connections, instances = []} = await adapters();
    const list = byId("adapter-list");
    list.replaceChildren();
    for (const m of manifests) {
      const line = node("div", "", "adapter-line");
      const remove = node("button", "移除声明", "quiet");
      remove.onclick = async () => {
        if (!confirm("只移除 " + m.id + " 的声明，保留已连接的会话和客户端插件。")) return;
        try { await adapters({action:"forget", id:m.id}); await probe("声明已移除。"); }
        catch (e) { adapterNote(e.message, true); }
      };
      line.append(node("b", m.name + " · " + m.id + " v" + m.version),
        node("span", "Skill · " + m.skill_mode, "muted"), remove);
      list.append(line);
      const sources = instances.filter(i => i.id === m.id);
      if (m.capabilities.session_discovery) {
        const online = sources.some(i => i.online);
        const count = sources.reduce((n,i) => n+i.sessions.filter(x=>!x.unavailable).length, 0);
        const summary = node("div", "", "adapter-line");
        const link = node("a", "前往协作面板选择会话", "quiet");
        link.href = "/tree-panel";
        summary.append(node("b", online ? "在线 · 可用历史会话 " + count : "等待适配器连接"), link);
        list.append(summary);
      }
    }
    const labels = {unknown:"等待就绪",idle:"空闲",busy:"忙碌",error:"异常",offline:"离线"};
    for (const c of connections) {
      const line = node("div", "", "adapter-line");
      const status = c.presence === "suspended" ? "已暂停" : labels[c.state];
      line.append(node("b", c.title), node("span", c.name + " · " + c.id + " v" + c.version),
        node("span", status, "badge " + (status === "空闲" ? "ready" : "")));
      if (!c.matches) line.append(node("span", "与导入声明不一致", "problem"));
      list.append(line);
    }
    const online = connections.filter(c => c.state !== "offline").length;
    adapterNote(notice + (connections.length ? "已连接 " + online + " / " + connections.length +
      " 个可见会话，连接状态不代表已完成任务验证。" : instances.some(i => i.online) ? "适配器在线，请在协作面板点击「添加历史会话」。" : "尚未检测到可见的 ALAP 会话。"));
  } catch (e) { adapterNote(e.message, true); }
  finally { button.disabled = false; }
}
byId("copy-prompt").onclick = async () => {
  const prompt = byId("adapter-prompt");
  try { await navigator.clipboard.writeText(prompt.value); adapterNote("已复制，请粘贴到目标 Harness。"); }
  catch { byId("prompt-box").open = true; prompt.select(); adapterNote("请手动复制已选中的提示词。"); }
};
byId("import-adapter").onclick = () => byId("adapter-file").click();
byId("adapter-file").onchange = async event => {
  const file = event.target.files[0];
  event.target.value = "";
  if (!file) return;
  try {
    if (file.size > 65536) throw new Error("声明文件不能超过 64 KiB。");
    const manifest = JSON.parse(await file.text());
    if (!manifest?.id || !manifest.name || !manifest.version) throw new Error("请选择独立的 adapter.json 声明。");
    if (manifest.id === "mcode" && !confirm("导入后将自动配置 MiniMax Code 的 3 份 Skill、MCP 和 Stop 钩子，并随服务同步可见会话标题、目录、ID 和更新时间。继续吗？")) return;
    if (manifest.id !== "mcode" && !confirm("登记 " + manifest.name + " (" + manifest.id + ") v" + manifest.version +
      "？同一 ID 的声明会被替换。")) return;
    const result = await adapters({action:"import", manifest});
    if (result.managed) {
      adapterNote("MiniMax 已配置，正在读取会话…");
      await new Promise(resolve=>setTimeout(resolve,1200));
    }
    await probe(result.managed ? "MiniMax 已配置。" : "已登记声明。");
  } catch (e) { adapterNote(e instanceof SyntaxError ? "JSON 格式无效。" : e.message, true); }
};
byId("probe").onclick = () => probe();
probe();
