"use strict";

fetch("/health", {cache:"no-store"}).then(r=>r.json()).then(info=>{
  if (!info.tree_service) return;
  const label = info.tree_service+" · "+location.port;
  document.title = label+" | "+document.title;
  document.querySelector(".heading").title = label;
}).catch(()=>{});

const get = id => document.getElementById(id);
const externalPrefix = "external:";
const messagePrefix = "message:";
const presenceLabels = {suspended: "已暂停", online: "在线", offline: "离线", unknown: "未上线"};
const favoriteStorage = "tree-panel.sidebar-history.v1";
const state = {
  threads: new Map(), external: new Map(), groups: [], selected: [], links: new Map(),
  favorites: new Map(), dshDesktop: [], dshToStart: new Set(),
  active: null, root: "", layout: "star", desktopRoot: true, busy: false, tasks: [],
  desktopChildren: true, topology: "tree", posts: [], stale: false,
};
const history = {harness: "codex", search: "", cursor: null, rows: new Map(), request: 0, loading: false};
const statusLabels = {
  queued: "排队中", running: "执行中", overdue: "软超时", completed: "已完成", failed: "失败", declined: "已拒绝",
  needs_clarification: "待澄清", clarification_limit: "已达澄清次数", waiting_subtask: "等待下级",
  suspended: "已暂停", taken_over: "上级已接管", resumable: "待续跑", buffered: "待回传", overall_timeout: "总时限已结束", timeout: "阶段超时",
  queue_timeout: "排队超时", clarification_timeout: "澄清超时", delivery_timeout: "回传超时",
  interrupted: "已中断", cancelled: "已取消",
  extension_requested: "等待加时审批", extension_denied: "加时被拒绝", extension_timeout: "加时审批超时",
};
const activityFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function placeholder(text) {
  return element("p", text, "empty");
}

function note(message, error = false) {
  const notice = get("notice");
  notice.textContent = message;
  notice.classList.toggle("error", error);
  notice.hidden = !message;
}

async function api(path, body) {
  const reply = await boardPanel.fetchPanel(path, body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json", "X-AgentLink-Panel":"1"}, body: JSON.stringify(body),
  });
  const data = await reply.json();
  if (path === "node-config" && reply.status === 404) throw new Error("当前服务尚未加载节点配置，请重启对应版本的服务。");
  if (!reply.ok) throw new Error(data.error || "请求失败");
  return data;
}

function currentGroup() {
  return state.groups.find(group => group.root_id === state.active);
}

function memberKey(member) {
  return member.thread_id || externalPrefix + member.session_id;
}

function isExternal(key) {
  return key.startsWith(externalPrefix);
}

function title(key) {
  const node = state.external.get(key);
  return displayName("codex", key) || externalTitle(node) || state.threads.get(key)?.title || node?.label || currentGroup()?.members
    .find(member => memberKey(member) === key)?.label || key;
}

const nodeNames = new Map();
const nativeTitles = new Map();
function displayName(harness, id, original) {
  return nodeNames.get(favoriteKey(harness, id)) || nativeTitles.get(favoriteKey(harness, id)) || original;
}

function renameButton(harness, id, current) {
  const button = element("button", "改名", "quiet");
  button.type = "button";
  button.setAttribute("aria-label", "修改 " + current + " 的节点名称");
  button.addEventListener("click", () => {
    const label = window.prompt("设置 AgentLink 节点名称（不修改原会话标题，最多 100 字）", current)?.trim();
    if (!label || label === current) return;
    return action(async () => {
      if (harness === "external") {
        await api("external-sessions/rename", {session_id:id, label});
      } else {
        await api("session-names", {harness, native_session_id:id, label});
      }
      nodeNames.set(favoriteKey(harness, id), label);
      state.groups = (await api("groups")).groups;
      renderGroups();
      renderThreads();
      renderDshDesktop();
      renderExternal();
      renderTasks();
      note("已更新 AgentLink 节点名称");
    });
  });
  return button;
}
function externalTitle(node) {
  if (!node) return "";
  if (nodeNames.has("external:" + node.session_id)) return nodeNames.get("external:" + node.session_id);
  if (!node.native_session_id) return "";
  const harness = node.backend === "deepseek-harness" ? "dsh" : node.backend;
  return displayName(harness, node.native_session_id, node.native_title);
}

function favoriteKey(harness, id) {
  return harness + ":" + id;
}

function favorites(harness) {
  return [...state.favorites.values()].filter(card => card.harness === harness);
}

function sidebarMembers() {
  return new Set([...state.selected, ...(currentGroup()?.members || []).map(memberKey)]);
}

function loadFavorites() {
  try {
    const saved = JSON.parse(localStorage.getItem(favoriteStorage) || "[]");
    for (const card of saved) {
      if (!["codex", "dsh", "opencode"].includes(card?.harness) || typeof card.native_session_id !== "string") continue;
      state.favorites.set(favoriteKey(card.harness, card.native_session_id), card);
      if (card.harness === "codex") state.threads.set(card.native_session_id, card);
    }
  } catch {
    // A new shortlist can still be used if browser storage is unavailable.
  }
}

function setFavorite(harness, card, add) {
  const id = card.native_session_id;
  const key = favoriteKey(harness, id);
  if (add) {
    const saved = {...card, harness};
    state.favorites.set(key, saved);
    if (harness === "codex") state.threads.set(id, saved);
  } else state.favorites.delete(key);
  try {
    localStorage.setItem(favoriteStorage, JSON.stringify([...state.favorites.values()]));
  } catch {
    note("浏览器无法保存侧栏选择，本次打开期间仍可使用。", true);
  }
  renderThreads();
  renderDshDesktop();
  renderExternal();
  if (harness === "dsh") void loadDshDesktop();
}

function removeFavoriteButton(harness, card) {
  const button = element("button", "取消常用", "quiet");
  button.type = "button";
  button.setAttribute("aria-label", "取消常用 " + (card.title || card.native_session_id));
  button.addEventListener("click", () => setFavorite(harness, card, false));
  return button;
}

function historyDetails(card) {
  const details = element("div", "", "entry history-card");
  const heading = element("strong", card.title || card.preview || "未命名会话", "entry-title");
  heading.title = heading.textContent;
  const summary = ["ID " + card.native_session_id.slice(-8)];
  if (Number.isFinite(card.updated_at)) summary.unshift(activityFormat.format(card.updated_at * 1000));
  const meta = element("small", summary.join(" · "));
  meta.title = card.native_session_id;
  details.append(heading, meta, element("small", card.workspace || "工作目录未知"));
  return details;
}

function option(select, value, label) {
  const item = element("option", label);
  item.value = value;
  select.append(item);
}

// Keep disclosure state when a background refresh replaces the session cards.
for (const source of document.querySelectorAll(".session-source")) {
  const list = source.querySelector(".threads");
  const count = source.querySelector(".source-count");
  const updateCount = () => {
    const total = list.querySelectorAll(":scope > :not(.empty)").length;
    count.textContent = total ? String(total) : "";
  };
  new MutationObserver(updateCount).observe(list, {childList: true});
  updateCount();
}

function renderGroups() {
  const list = get("groups");
  list.replaceChildren();
  if (!state.groups.length) list.append(placeholder("还没有保存的协作组"));
  for (const group of state.groups) {
    const root = group.members.find(member => member.session_id === group.root_id);
    const item = element("button", "", "group");
    item.type = "button";
    item.classList.toggle("current", group.root_id === state.active);
    const label = group.graph_id ? group.members.slice(0, 2).map(member => title(memberKey(member))).join(" · ") :
      title(memberKey(root)) || root.label;
    const type = group.topology === "hybrid" ? "Hybrid" : group.graph_id ? "Graph" : "Tree";
    item.append(element("strong", label),
                element("span", type + " · " + group.members.length + " 个节点",
                        "group-meta"));
    item.addEventListener("click", () => openGroup(group));
    list.append(item);
  }
}

function fixedRoot(key) {
  const group = currentGroup();
  return Boolean(group && !group.graph_id && state.topology === "tree" && key === state.root);
}

function chooseMember(id, checked) {
  if (!checked && fixedRoot(id)) return;
  state.selected = checked ? [...state.selected, id] : state.selected.filter(value => value !== id);
  if (!checked) {
    graphEditor.edges = graphEditor.edges.filter(edge => edge.source_id !== id && edge.target_id !== id);
    graphEditor.positions.delete(id);
    if (graphEditor.manager === id) graphEditor.manager = "";
    if (graphEditor.from === id) graphEditor.from = "";
  }
  graphEditor.feedback = "";
  if (!state.selected.includes(state.root)) state.root = state.selected[0] || "";
  if (state.topology === "tree" && state.layout === "custom" && state.root && id !== state.root) {
    if (checked) {
      state.links.set(id, state.root);
    } else {
      state.links.delete(id);
      for (const [child, parent] of state.links) {
        if (parent === id) state.links.set(child, state.root);
      }
    }
  }
  renderEditor();
}

function threadEntry(thread) {
  const id = thread.thread_id;
  const entry = element("label", "", "entry");
  const check = element("input");
  check.type = "checkbox";
  check.checked = state.selected.includes(id);
  check.disabled = state.groups.some(group => group.members.some(member => member.thread_id === id &&
    (group.root_id !== state.active ||
     (state.topology === "tree" && !group.graph_id && member.session_id === group.root_id))));
  const details = element("div");
  const activity = ["ID " + id.slice(-8)];
  if (Number.isFinite(thread.updated_at)) activity.unshift(activityFormat.format(thread.updated_at * 1000));
  if (thread.source === "exec") activity.unshift("命令行任务");
  const titleLine = element("strong", thread.title, "entry-title");
  titleLine.title = thread.title;
  const meta = element("small", activity.join(" · "));
  meta.title = id;
  details.append(titleLine, meta, element("small", thread.cwd || "工作目录未知"));
  check.addEventListener("change", () => {
    chooseMember(id, check.checked);
    if (!check.checked && currentGroup()?.members.some(member => member.thread_id === id)) {
      note("待移出。保存绑定后生效。");
    }
  });
  entry.append(check, details);
  return entry;
}

function renderExternal() {
  const list = get("opencode-sessions");
  const external = get("external-sessions");
  const sections = new Map();
  list.replaceChildren();
  external.replaceChildren();
  function section(node) {
    if (node.backend === "opencode") return list;
    const backend = node.backend || "外部 Harness";
    if (!sections.has(backend)) {
      const title = node.adapter_name || backend.replace(/^alap:/, "");
      const rows = element("div", "", "threads");
      external.append(element("h3", title, "thread-group"), rows);
      sections.set(backend, rows);
    }
    return sections.get(backend);
  }
  const members = sidebarMembers();
  const opencode = new Map(favorites("opencode").map(card => [card.native_session_id, card]));
  const nodes = new Map([...state.external].filter(([key, node]) => node.backend !== "deepseek-harness" &&
    (node.backend !== "opencode" || opencode.has(node.native_session_id) || members.has(key))));
  const registered = new Set([...nodes.values()].filter(node => node.backend === "opencode").map(node => node.native_session_id));
  for (const member of currentGroup()?.members || []) {
    const key = memberKey(member);
    const node = state.external.get(key);
    if (isExternal(key) && !nodes.has(key) && !(node?.backend === "deepseek-harness" && node.native_session_id)) nodes.set(key, {
      ...member, backend: "外部 Harness", root_id: state.active,
    });
  }
  const ordered = [...nodes].sort(([, a], [, b]) =>
    Number(b.presence?.status === "online") - Number(a.presence?.status === "online"));
  for (const [key, node] of ordered) {
    const row = element("label", "", "entry");
    const check = element("input");
    check.type = "checkbox";
    check.checked = state.selected.includes(key);
    const unavailable = (node.root_id && node.root_id !== state.active) || node.bound;
    check.disabled = fixedRoot(key) || (Boolean(unavailable) && !check.checked);
    const details = element("div");
    const member = currentGroup()?.members.find(item => memberKey(item) === key);
    const presence = presenceLabels[node.presence?.status] || member?.connection.state;
    const displayTitle = externalTitle(node) || node.label;
    details.append(element("strong", displayTitle, "entry-title"),
      element("small", [presence, "节点 ID " + node.session_id.slice(-8)].filter(Boolean).join(" · ")));
    if (node.label !== displayTitle || (!node.native_title && node.native_preview && displayTitle === node.label)) {
      const text = node.label !== displayTitle ? "Tree 节点名 · " + node.label : "首条消息 · " + node.native_preview;
      const caption = element("small", text, "entry-title");
      caption.title = text;
      details.append(caption);
    }
    if (node.workspace) details.append(element("small", node.workspace));
    if (node.native_session_id) {
      const origin = element("small", "原会话 ID " + node.native_session_id.slice(-8));
      origin.title = node.native_session_id;
      details.append(origin);
    } else {
      details.append(element("small", "尚未上报原会话 ID"));
    }
    if (!unavailable) {
      const status = member ? (check.checked ? "已绑定" : "待移出 · 保存后解除绑定") :
        (check.checked ? "待接入 · 保存后绑定" : "未绑定");
      details.append(element("small", status));
    }
    if (unavailable) details.append(element("small", node.bound ? "已有独立绑定" : "已在其他协作组"));
    check.setAttribute("aria-label", "选择 " + displayTitle);
    check.addEventListener("change", () => {
      if (state.busy) { check.checked = state.selected.includes(key); return; }
      chooseMember(key, check.checked);
      renderExternal();
    });
    row.append(check, details);
    const entry = element("div", "", "external-entry");
    entry.append(row);
    if (state.external.has(key)) {
      const actions = element("div", "", "external-actions");
      if (node.catalog_selected && node.backend.startsWith("alap:")) {
        const remove = element("button", "取消常用", "quiet");
        remove.type = "button";
        remove.setAttribute("aria-label", "取消常用 " + displayTitle);
        remove.addEventListener("click", () => action(async () => {
          if (node.root_id || node.bound || member) {
            throw new Error("请先从协作组移出该会话并保存绑定，再取消常用。");
          }
          await api("adapters", {action:"select", id:node.backend.slice(5), instance_id:node.instance_id,
            native_session_id:node.native_session_id, selected:false});
          if (state.selected.includes(key)) chooseMember(key, false);
          await loadExternal();
          note("已取消常用，原会话仍保留在历史记录中。");
        }));
        actions.append(remove);
      }
      actions.append(node.backend === "opencode" && node.native_session_id
        ? renameButton("opencode", node.native_session_id, displayTitle)
        : renameButton("external", node.session_id, displayTitle));
      const favorite = node.backend === "opencode" && opencode.get(node.native_session_id);
      if (favorite) actions.append(removeFavoriteButton("opencode", favorite));
      entry.append(actions);
    }
    section(node).append(entry);
  }
  for (const card of opencode.values()) {
    if (registered.has(card.native_session_id)) continue;
    const entry = element("div", "", "external-entry");
    const name = displayName("opencode", card.native_session_id, card.title);
    const details = historyDetails({...card, title:name});
    details.className = "";
    const row = element("label", "", "entry");
    const attach = element("input");
    attach.type = "checkbox";
    attach.setAttribute("aria-label", "选择 " + (card.title || card.native_session_id));
    row.append(attach, details);
    attach.addEventListener("change", () => {
      if (!attach.checked || state.busy) { attach.checked = false; return; }
      attach.disabled = true;
      return action(async () => {
        const prepared = await api("opencode-sessions/prepare", {native_session_id: card.native_session_id});
        const sessions = await api("external-sessions");
        state.external = new Map(sessions.sessions.map(node => [externalPrefix + node.session_id, node]));
        const key = externalPrefix + prepared.session_id;
        const node = state.external.get(key);
        if (!node || (node.root_id && node.root_id !== state.active) || node.bound) {
          renderExternal();
          throw new Error("这个 OpenCode 节点当前无法加入本组。");
        }
        if (!state.selected.includes(key)) chooseMember(key, true);
        renderExternal();
        note("已选中 OpenCode 会话，请保存绑定。");
      }).finally(() => { attach.checked = false; attach.disabled = false; });
    });
    const actions = element("div", "", "external-actions");
    actions.append(removeFavoriteButton("opencode", card), renameButton("opencode", card.native_session_id, name));
    entry.append(row, actions);
    list.append(entry);
  }
  if (!list.childElementCount) list.append(placeholder("尚未添加会话"));
}

function dshSidebarCards() {
  const cards = new Map(favorites("dsh").map(card => [card.native_session_id, {
    ...card, available: false, writer: "unknown",
  }]));
  for (const key of sidebarMembers()) {
    const node = state.external.get(key);
    if (node?.backend !== "deepseek-harness" || !node.native_session_id) continue;
    const id = node.native_session_id;
    cards.set(id, {...cards.get(id), ...node, native_session_id: id,
      title: node.native_title || node.label, available: false, writer: "unknown"});
  }
  for (const card of state.dshDesktop) {
    if (cards.has(card.native_session_id)) cards.set(card.native_session_id, card);
  }
  return cards;
}

function renderDshDesktop() {
  const list = get("dsh-desktop-sessions");
  list.replaceChildren();
  const cards = dshSidebarCards();
  if (!cards.size) list.append(placeholder("尚未添加会话"));
  for (const session of cards.values()) {
    const card = element("div", "", "external-entry");
    const row = element("label", "", "entry");
    const details = element("div");
    const title = displayName("dsh", session.native_session_id, session.title) || session.preview || "未命名 DeepSeek 对话";
    const writer = {busy: "BUSY · 写入锁被持有", ready: "未检测到写入锁", unknown: "占用状态待确认"};
    const heading = element("strong", title, "entry-title");
    heading.title = title;
    details.append(heading, element("small", session.workspace), element("small", writer[session.writer]));
    if (session.presence) details.append(element("small", "适配器 · " + presenceLabels[session.presence.status]));
    if (session.available === false) details.append(element("small", "原会话文件不可用"));
    const unavailable = session.bound || (session.root_id && session.root_id !== state.active);
    if (unavailable) details.append(element("small", session.bound ? "已有独立绑定" : "已在其他协作组"));
    const key = session.session_id && externalPrefix + session.session_id;
    const chosen = state.selected.includes(key);
    const saved = currentGroup()?.members.some(member => member.session_id === session.session_id);
    if (!unavailable) {
      const status = saved ? (chosen ? "已绑定" : "待移出 · 保存后解除绑定") :
        (chosen ? "待接入 · 保存后绑定" : "未绑定");
      details.append(element("small", status));
    }
    const select = element("input");
    select.type = "checkbox";
    select.checked = chosen;
    select.disabled = state.busy || fixedRoot(key) || (!chosen && (session.available === false || Boolean(unavailable)));
    select.setAttribute("aria-label", "选择 " + title);
    select.addEventListener("change", () => action(async () => {
      if (chosen) {
        state.dshToStart.delete(session.session_id);
        chooseMember(key, false);
        note(saved ? "待移出。保存绑定后生效。" : "已取消接入");
        return;
      }
      if (saved) {
        chooseMember(key, true);
        note("已选回当前协作组");
        return;
      }
      const prepared = await api("dsh-desktop-sessions/prepare", {native_session_id: session.native_session_id});
      await loadExternal();
      if (!prepared.desktop_native) state.dshToStart.add(prepared.session_id);
      chooseMember(externalPrefix + prepared.session_id, true);
      renderExternal();
      await loadDshDesktop();
      note("已选中 DeepSeek 对话，请保存绑定");
    }));
    const actions = element("div", "", "external-actions");
    row.append(select, details);
    if (state.favorites.has(favoriteKey("dsh", session.native_session_id))) {
      actions.append(removeFavoriteButton("dsh", session));
    }
    actions.append(renameButton("dsh", session.native_session_id, title));
    if (session.root_id && session.root_id === state.active && session.launch && session.available !== false) {
      const starting = session.launch === "starting";
      const launch = element("button", starting ? "启动中" : "启动适配器", "quiet outline");
      launch.type = "button";
      launch.disabled = starting;
      launch.addEventListener("click", () => action(async () => {
        const result = await api("external-sessions/start", {session_id: session.session_id});
        await loadDshDesktop();
        note(result.status === "online" ? "适配器已在线" : "正在启动原会话的适配器");
      }));
      actions.append(launch);
    }
    card.append(row, actions);
    list.append(card);
  }
}

function renderThreads() {
  const list = get("threads");
  const cards = new Map(favorites("codex").map(card => [card.native_session_id, card]));
  for (const id of sidebarMembers()) {
    if (!isExternal(id) && !cards.has(id)) cards.set(id, state.threads.get(id) || {thread_id: id, title: title(id)});
  }
  list.replaceChildren();
  if (!cards.size) list.append(placeholder("尚未添加会话"));
  for (const [id, card] of cards) {
    const row = element("div", "", "external-entry");
    const name = displayName("codex", id, card.title);
    row.append(threadEntry({...card, title:name}));
    const actions = element("div", "", "external-actions");
    if (state.favorites.has(favoriteKey("codex", id))) actions.append(removeFavoriteButton("codex", card));
    actions.append(renameButton("codex", id, name));
    row.append(actions);
    list.append(row);
  }
}

function orderedThreads() {
  if (!state.root) return [];
  const children = state.selected.filter(key => key !== state.root);
  return [state.root, ...children];
}

function diagramLinks() {
  const order = orderedThreads();
  return order.slice(1).flatMap((child, index) => {
    const parent = state.layout === "star" ? state.root :
      state.layout === "chain" ? order[index] : state.links.get(child);
    return order.includes(parent) && child !== parent ? [{parent_id: parent, child_id: child}] : [];
  });
}

function waitingForWriter(connection) {
  return connection?.error?.includes("already has an active writer");
}

function drawTree() {
  const canvas = get("tree");
  const graph = state.topology !== "tree";
  canvas.classList.toggle("graph", graph);
  canvas.setAttribute("aria-label", graph ? "平级连接预览" : "父子关系预览");
  if (graph) return drawGraph();
  canvas.replaceChildren();
  if (!state.root) {
    canvas.append(placeholder("勾选至少两个会话，预览连接关系"));
    return;
  }
  const links = diagramLinks();
  const group = currentGroup();
  const seen = new Set();
  function branch(thread, root = false) {
    if (seen.has(thread)) return null;
    seen.add(thread);
    const row = element("li");
    const node = element("div", "", root ? "tree-node root" : "tree-node");
    node.append(element("strong", title(thread)));
    if (root) node.append(element("span", "主会话", "pill"));
    if (!root && !isExternal(thread)) {
      const remove = element("button", "移出", "quiet");
      remove.type = "button";
      remove.disabled = state.busy;
      remove.setAttribute("aria-label", "移出 " + title(thread));
      remove.addEventListener("click", () => {
        chooseMember(thread, false);
        renderThreads();
        if (group?.members.some(member => member.thread_id === thread)) note("待移出。保存绑定后生效。");
      });
      node.append(remove);
    }
    const connection = group?.members.find(member => memberKey(member) === thread)?.connection;
    if ((isExternal(thread) || group?.enabled || (root && group?.desktop_root)) && connection) {
      const writerBusy = waitingForWriter(connection);
      const status = element("span", writerBusy ? "等待释放" : connection.state, "pill");
      if (connection.error && !writerBusy) status.title = connection.error;
      node.append(status);
    }
    row.append(node);
    const children = element("ul", "", "tree-list");
    for (const relation of links.filter(link => link.parent_id === thread)) {
      const child = branch(relation.child_id);
      if (child) children.append(child);
    }
    if (children.childElementCount) row.append(children);
    return row;
  }
  const top = element("ul", "", "tree-list");
  top.append(branch(state.root, true));
  canvas.append(top);
  const members = group?.enabled ? group.members :
    group?.desktop_root ? group.members.filter(member => member.session_id === group.root_id) : [];
  if (members.some(member => waitingForWriter(member.connection))) {
    canvas.append(element("p", "Codex 可能在对话空闲时继续持有写入权。请退出占用这些对话的桌面应用或终端，保留面板和 Python 服务。面板会自动重试。",
                           "connection-error"));
  }
  for (const member of members) {
    if (member.connection.error && !waitingForWriter(member.connection)) {
      canvas.append(element("p", member.label + " · " + member.connection.error, "connection-error"));
    }
  }
  const waiting = orderedThreads().filter(id => !seen.has(id));
  if (waiting.length) canvas.append(placeholder("尚未连到主会话 · " + waiting.map(title).join("、")));
}

function renderRecovery(group, blocked) {
  const recovery = get("recovery");
  recovery.replaceChildren();
  for (const member of group?.members || []) {
    const reason = member.connection?.pause_reason;
    const probe = member.connection?.quota_probe;
    if (!reason && probe?.phase === "trial") {
      recovery.append(element("div", member.label + " · 等待实际任务验证额度"));
    }
    if (!reason) continue;
    const row = element("div", member.label + " · " + (reason === "usage_limit_exceeded" ? "额度耗尽" :
      reason === "worker_offline" ? "等待适配器重新上线" : reason));
    if (probe?.next_probe_at) {
      const localTime = seconds => new Date(seconds * 1000).toLocaleString();
      if (probe.reset_at) row.append(" · 额度重置 " + localTime(probe.reset_at));
      row.append(" · 下次探测 " + localTime(probe.next_probe_at));
    }
    if (reason !== "worker_offline") {
      const resume = element("button", "恢复节点", "quiet");
      resume.type = "button";
      resume.disabled = state.busy || blocked;
      resume.addEventListener("click", () => action(async () => {
        await api("resume-node", {root_id: group.root_id, session_id: member.session_id, revision: group.revision});
        state.groups = (await api("groups")).groups;
        note("已恢复，未接管的暂停任务将重新排队。");
      }));
      row.append(resume);
    }
    recovery.append(row);
  }
}

// Keep role text out of polling, topology drafts, and browser storage.
function initNodeConfig() {
  const dialog = get("node-dialog"), picker = get("node-member");
  const role = get("node-role"), prompt = get("node-prompt");
  const fields = get("node-fields"), status = get("node-status");
  let config, group, session, pending = false, generation = 0;

  function message(text, error = false) {
    status.textContent = text;
    status.classList.toggle("error", error);
  }
  function dirty() {
    return config && (prompt.value !== config.prompt || role.value !== config.role);
  }
  function refresh() {
    fields.disabled = !config || pending;
    picker.disabled = pending;
    get("node-count").textContent = prompt.value.length + " / 4000";
    get("node-clear").disabled = fields.disabled || !(role.value || prompt.value);
    get("node-save").disabled = fields.disabled || !dirty();
    get("node-close").disabled = pending;
  }
  function discard() {
    return !dirty() || confirm("放弃本节点尚未保存的修改？");
  }
  async function request(action) {
    const id = ++generation;
    const save = action === "save";
    pending = true;
    message(save ? "正在保存…" : "正在读取…");
    refresh();
    try {
      const result = await api("node-config", {
        action, root_id:group.root_id, revision:group.revision, session_id:session,
        ...(save ? {role:role.value, prompt:prompt.value, version:config.version} : {}),
      });
      if (generation !== id || result.session_id !== session) return;
      config = result;
      role.value = config.role;
      prompt.value = config.prompt;
      message(save ? (config.role ? "已保存，下次协作生效。" : "已清空，恢复默认协作行为。") :
        (config.role ? "已配置 · 版本 " + config.version : "尚未设置角色，当前使用默认协作行为。"));
    } catch (error) {
      if (generation === id) message(error.message, true);
    } finally {
      if (generation === id) { pending = false; refresh(); }
    }
  }
  function selectMember() {
    session = picker.value;
    config = null;
    role.value = prompt.value = "";
    void request("read");
  }
  get("open-node-config").addEventListener("click", () => {
    group = currentGroup();
    if (!group || state.stale || graphChanged(group) || group.members.length !== state.selected.length ||
        group.members.some(member => !state.selected.includes(memberKey(member)))) {
      return note("请先保存绑定或重新载入协作组。", true);
    }
    if (group.strict && boardPanel.locked()) {
      get("board").open = true;
      get("board-key").focus();
      return note("请先在 Strict 协作黑板解锁，再配置节点。", true);
    }
    picker.replaceChildren();
    for (const m of group.members) {
      const key = memberKey(m);
      const source = m.thread_id ? "Codex" : state.external.get(key)?.backend || "外部节点";
      const root = !group.graph_id && group.root_id === m.session_id ? "主会话 · " : "";
      option(picker, m.session_id, root + title(key) + " · " + source + " · " + m.session_id.slice(-6));
    }
    dialog.showModal();
    selectMember();
  });
  picker.addEventListener("change", () => {
    if (pending || !discard()) { picker.value = session; return; }
    selectMember();
  });
  fields.addEventListener("input", () => { refresh(); message(dirty() ? "有未保存的修改" : "未修改"); });
  get("node-clear").addEventListener("click", () => {
    role.value = prompt.value = "";
    message("点击保存配置后清空。");
    refresh();
  });
  get("node-form").addEventListener("submit", event => {
    event.preventDefault();
    if (pending || !dirty()) return;
    if (Boolean(role.value.trim()) !== Boolean(prompt.value.trim())) return message("请同时填写角色名称和提示词。", true);
    void request("save");
  });
  get("node-close").addEventListener("click", () => { if (!pending && discard()) dialog.close(); });
  dialog.addEventListener("cancel", event => { if (pending || !discard()) event.preventDefault(); });
  dialog.addEventListener("close", () => {
    generation++;
    config = group = session = null;
    pending = false;
    role.value = prompt.value = "";
    picker.replaceChildren();
  });
  window.addEventListener("pagehide", () => dialog.close());
}

initNodeConfig();

function renderEditor() {
  const group = currentGroup();
  const graph = state.topology !== "tree";
  const changed = graphChanged(group);
  const blocked = changed || state.stale;
  get("open-node-config").disabled = state.busy;
  get("open-node-config").title = group && !blocked ? "编辑各会话的长期职责" : "请先保存绑定或重新载入协作组";
  boardPanel.editor(blocked);
  renderRecovery(group, blocked);
  get("reload-group").hidden = !blocked;
  get("reload-group").disabled = state.busy;
  get("mode-tree").setAttribute("aria-pressed", String(!graph));
  const hybrid = state.topology === "hybrid";
  get("mode-graph").setAttribute("aria-pressed", String(state.topology === "graph"));
  get("mode-hybrid").setAttribute("aria-pressed", String(hybrid));
  get("edge-kind-field").hidden = !hybrid;
  get("edge-kind").disabled = state.busy;
  get("topology-title").textContent = hybrid ? "混合连接" : graph ? "平级连接" : "父子关系";
  get("graph-controls").hidden = !graph;
  get("graph-admin-field").hidden = !graph;
  get("root-field").hidden = graph;
  get("root-owner-field").hidden = graph || !state.root || isExternal(state.root);
  get("children-owner-label").textContent = graph ? "Codex 运行位置" : "Codex 下级运行位置";
  const layout = get("layout");
  layout.replaceChildren();
  for (const [key, label] of Object.entries(hybrid ? {custom: "自定义混合关系"} : graph ? graphLayouts : treeLayouts)) option(layout, key, label);
  layout.disabled = state.busy;
  if (graph) {
    const admin = get("graph-admin");
    admin.replaceChildren();
    option(admin, "", "仅用户管理");
    for (const id of state.selected) option(admin, id, "用户及 " + title(id));
    admin.value = graphEditor.manager;
    admin.disabled = state.busy;
  }
  const root = get("root");
  const codexThreads = state.selected.filter(key => !isExternal(key));
  get("children-owner-field").hidden = !codexThreads.some(id => graph || id !== state.root);
  root.replaceChildren();
  if (!state.selected.length) option(root, "", "请先选择会话");
  for (const id of state.selected) option(root, id, title(id) + " · " + (isExternal(id) ? state.external.get(id)?.backend || "外部" : "Codex"));
  root.value = state.root;
  root.disabled = Boolean(group && !group.graph_id) || !state.selected.length || state.busy;
  get("layout").value = state.layout;
  get("root-owner").value = state.desktopRoot ? "desktop" : "panel";
  get("root-owner").disabled = state.busy;
  get("children-owner").value = state.desktopChildren ? "desktop" : "panel";
  get("children-owner").disabled = state.busy;
  const selectedCount = state.selected.length;
  const caption = [
    "请选择主会话和至少一个下级节点，可跨 Harness。",
    "已选 1 个节点。请再勾选一个对话或外部节点作为下级。",
  ];
  get("group-caption").textContent = group ? "当前版本 " + group.revision :
    !state.root ? caption[0] : caption[selectedCount] ?? "已选 " + selectedCount + " 个节点，可以保存绑定。";
  if (graph) {
    get("group-caption").textContent = hybrid ?
      (group ? "当前版本 " + group.revision + " · " : "") + "至少两个会话。上级可向下派单，平级可互派，普通消息可双向发送。" :
      selectedCount < 2 ? "请从侧栏选择至少两个平级会话。" :
      (group ? "当前版本 " + group.revision + " · " : "") + "每个成员都可以主动发起协作。";
  }
  if (changed) get("group-caption").textContent += " · 尚未保存";
  get("save-group").disabled = state.busy || state.stale || (graph ? selectedCount < 2 || selectedCount > 32 :
    !state.root || (!group && selectedCount < 2));
  if (graph && selectedCount > 32) get("group-caption").textContent = "每个 Graph 最多支持 32 个会话。";
  get("unlink").hidden = !group;
  get("unlink").disabled = state.busy || state.stale;
  const parents = get("parents");
  parents.replaceChildren();
  parents.hidden = graph || !state.root || selectedCount < 2;
  get("edge-review").hidden = !graph;
  if (graph) renderEdgeControls();
  if (!parents.hidden) {
    const currentParents = new Map(diagramLinks().map(link => [link.child_id, link.parent_id]));
    parents.append(element("p", "直接调整上级会切换到自定义布局。修改后点击「保存绑定」。", "muted"));
    for (const child of orderedThreads().slice(1)) {
      const label = element("label", title(child) + " 的上级");
      const picker = element("select");
      picker.setAttribute("aria-label", label.textContent);
      option(picker, "", "待命（无直属上级）");
      picker.disabled = state.busy || state.stale;
      for (const id of state.selected) {
        if (id !== child && !hasAncestor(currentParents, id, child)) option(picker, id, title(id));
      }
      picker.value = currentParents.get(child) || "";
      picker.addEventListener("change", () => {
        state.layout = "custom";
        state.links = currentParents;
        state.links.set(child, picker.value);
        renderEditor();
        note("上级已调整，保存绑定后生效。");
      });
      label.append(picker);
      parents.append(label);
    }
  }
  drawTree();
  renderDshDesktop();
  get("graph-send").hidden = blocked || !group?.graph_id;
  get("graph-budgets").hidden = true;
  get("graph-topic-field").hidden = true;
  get("dispatch").hidden = blocked;
  get("workspace-field").hidden = true;
  for (const id of ["stage-budget", "task-budget"]) get(id).disabled = true;
  get("graph-activity").hidden = !group?.graph_id;
  get("tasks-title").textContent = graph ? "协作与消息" : "任务与回包";
  if (blocked) {
    get("send-task").disabled = true;
    get("dispatch-hint").hidden = false;
    get("dispatch-hint").textContent = state.stale ? "协作组已被更新。重新载入后可发起协作。" :
      "连接已修改。保存绑定后可按新连接发送，重新载入可撤销编辑。";
    return;
  }
  if (group?.strict && boardPanel.locked()) {
    get("dispatch").hidden = true;
    get("dispatch-hint").hidden = false;
    get("dispatch-hint").textContent = "本组已开启 Strict。请先在「Strict 协作黑板」解锁，查看任务或操作协作组。";
    return;
  }
  if (graph && !group) {
    get("dispatch").hidden = true;
    get("dispatch-hint").hidden = false;
    get("dispatch-hint").textContent = "保存绑定后即可选择发起会话并发送协作请求或消息。";
    return;
  }
  if (group?.graph_id) return graphRecipientOptions(group);
  get("destination-field").hidden = false;
  get("dispatch").classList.remove("single-target");
  get("destination-label").textContent = "执行入口";
  get("instruction-label").textContent = "任务内容";
  get("instruction").maxLength = 10000;
  const target = get("destination");
  const previous = target.value;
  target.replaceChildren();
  const delegations = element("optgroup");
  delegations.label = "由主会话委托";
  for (const link of group?.links.filter(link => link.parent_id === group.root_id) || []) {
    const member = group.members.find(node => node.session_id === link.child_id);
    if (boardPanel.access(group.root_id,member.session_id)==="exchange") continue;
    option(delegations, member.session_id, title(memberKey(member)));
  }
  if (group?.enabled && group.members.some(node => node.session_id === group.root_id && node.thread_id)) option(delegations, "root", "由主会话决定分工");
  if (delegations.childElementCount) target.append(delegations);
  if (group?.enabled) {
    const messages = element("optgroup");
    messages.label = "发用户消息到原会话";
    for (const member of group.members.filter(node => node.thread_id)) {
      option(messages, messagePrefix + member.session_id, title(memberKey(member)));
    }
    target.append(messages);
  }
  if ([...target.options].some(item => item.value === previous)) target.value = previous;
  syncAccess();
  target.disabled = !target.options.length;
  get("send-task").disabled = target.disabled || state.busy;
  get("workspace-field").hidden = target.disabled || target.value === "root" || target.value.startsWith(messagePrefix);
  get("send-task").textContent = target.value.startsWith(messagePrefix) ? "消息入队" : "发出委托";
  const dispatchHint = get("dispatch-hint");
  const externalRoot = group?.members.some(node => node.session_id === group.root_id && !node.thread_id);
  dispatchHint.hidden = !externalRoot && !target.disabled;
  if (externalRoot) {
    dispatchHint.textContent = "请在主会话原窗口要求它自主分工。这里可直接指定下级。";
    return;
  }
  dispatchHint.textContent = group ? "主会话当前没有可选的执行入口。请设置直属下级并保存。" :
    "保存绑定后即可选择执行入口并发出委托。";
}

function openGroup(group) {
  state.stale = false;
  get("graph-topic").replaceChildren();
  get("stage-budget").value = "";
  resetWorkspace();
  get("task-budget").value = "";
  state.active = group?.root_id || null;
  get("board-shortcut").href = "/tree-panel/blackboard" +
    (state.active ? "?root=" + encodeURIComponent(state.active) : "");
  boardPanel.reset(group);
  state.selected = group?.members.map(memberKey) || [];
  state.root = group ? memberKey(group.members.find(member => member.session_id === group.root_id)) : "";
  state.layout = group?.template || "star";
  state.topology = group?.topology || "tree";
  resetGraphEditor(group);
  get("operation").value = "request";
  get("sender").replaceChildren();
  state.posts = [];
  renderGraphPosts();
  state.desktopRoot = group ? Boolean(group.desktop_root) : true;
  state.desktopChildren = group ? Boolean(group.desktop_children) : true;
  state.links = new Map();
  state.dshToStart.clear();
  if (group) {
    const threads = new Map(group.members.map(member => [member.session_id, memberKey(member)]));
    for (const link of group.links) state.links.set(threads.get(link.child_id), threads.get(link.parent_id));
  }
  state.tasks = [];
  note("");
  renderGroups();
  renderThreads();
  renderExternal();
  renderEditor();
  renderTasks();
  void loadDshDesktop();
  reloadTasks().catch(error => note(error.message, true));
}

function renderTasks() {
  const list = get("tasks");
  list.replaceChildren();
  get("task-counter").textContent = state.tasks.length + " 项";
  if (!state.tasks.length) list.append(placeholder("暂无任务记录"));
  for (const task of state.tasks) {
    const row = element("div", "", "task");
    const heading = element("div", "", "section-caption");
    const waiting = task.wait_reason === "dsh_session_busy";
    const status = task.wait_reason === "workspace_changed" ? "工作目录或文件路径已改变" :
      task.wait_reason === "workspace_busy" ? "等待工作区释放" :
      task.waiting_for === "any_update" ? "等待下一条更新" :
      waiting && ["queued", "resumable"].includes(task.status) ? "等待 DeepSeek 原会话释放" :
      waiting && ["queue_timeout", "overall_timeout"].includes(task.status) ? "等待原会话释放超时" :
        statusLabels[task.status] || task.status;
    const member = currentGroup()?.members.find(item => item.session_id === task.child_id);
    const executor = member ? title(memberKey(member)) : task.child_label;
    const route = task.topic_id ? graphMemberLabel(task.parent_id) + " → " + executor : executor;
    heading.append(element("strong", route), element("span", status, "pill"));
    const detail = task.topic_id ? "主题 " + task.topic_id.slice(-8) + " · 任务 " + task.task_id.slice(-8) +
      (task.upstream_id ? " · 依赖来源 " + task.upstream_id.slice(-8) : "") : task.task_id;
    row.append(heading, element("p", detail, "muted"));
    if (task.status === "suspended") {
      const reason = task.pause?.reason;
      row.append(element("p", reason === "usage_limit_exceeded" ? "适配器报告额度耗尽" :
        reason === "worker_offline" ? "适配器心跳中断" : reason || "已暂停", "muted"));
    }
    if (task.status === "overdue" || task.alert === "budget_exhausted") {
      const last = task.last_child_message_at ? new Date(task.last_child_message_at * 1000).toLocaleTimeString() : "暂无";
      const worker = presenceLabels[task.worker_presence?.status] || "未知";
      const phase = task.alert === "budget_exhausted" ? "总预算已用完" : "阶段超时";
      row.append(element("p", phase + " · 硬截止还剩 " + Math.ceil(task.hard_remaining_seconds) +
        " 秒 · 适配器" + worker + " · 最近子节点消息 " + last + "。模型是否仍在执行尚未确认。", "muted"));
      if (task.status === "overdue" && !task.upstream_id) {
        const grant = element("button", "从现在起再给 120 秒", "quiet");
        grant.type = "button";
        grant.addEventListener("click", () => action(async () => {
          await api("grant-time", {root_id: state.active, graph_id: currentGroup()?.graph_id,
            task_id: task.task_id, alert_seq: task.alert_seq, seconds: 120});
          await reloadTasks();
          note("已更新当前阶段时限，实际截止时间受总预算上限约束。");
        }));
        row.append(grant);
      }
    }
    if (task.write_files?.length) row.append(element("p", "可写 · " + task.write_files.join("、"), "muted"));
    if (task.read_files?.length) row.append(element("p", "只读 · " + task.read_files.join("、"), "muted"));
    if (task.status === "extension_requested" && task.result) {
      row.append(element("pre", task.result.reason + (task.result.progress ? "\n\n" + task.result.progress : "")));
      if (task.upstream_id) {
        row.append(element("p", "等待请求发起会话审批", "muted"));
        list.append(row);
        continue;
      }
      const form = element("form", "", "dispatch");
      const fields = [
        ["批准阶段秒数", task.result.requested_seconds, 1], ["总时限追加秒数", 0, 0],
      ].map(([label, value, min]) => {
        const field = element("label", label);
        const input = element("input");
        input.type = "number";
        input.required = true;
        input.min = min;
        input.value = value;
        field.append(input);
        form.append(field);
        return input;
      });
      const approve = element("button", "批准加时", "primary");
      approve.type = "submit";
      const deny = element("button", "拒绝加时", "quiet outline");
      deny.type = "button";
      const decide = (approved, total) => action(async () => {
        await api("extension-decision", {root_id: state.active, graph_id: currentGroup()?.graph_id,
          task_id: task.task_id, event_seq: task.result_seq,
          approved_seconds: approved, total_extension_seconds: total});
        await reloadTasks();
        note(approved ? "已批准加时，任务等待重新领取。" : "已拒绝加时。");
      });
      form.addEventListener("submit", event => {
        event.preventDefault();
        decide(fields[0].valueAsNumber, fields[1].valueAsNumber);
      });
      deny.addEventListener("click", () => decide(0, 0));
      const actions = element("div", "", "actions");
      actions.append(approve, deny);
      form.append(actions);
      row.append(form);
    } else if (task.status === "needs_clarification" && task.result && task.topic_id) {
      row.append(element("pre", task.result.question));
      if (task.upstream_id) {
        row.append(element("p", "等待请求发起会话补充说明", "muted"));
      } else {
        const form = element("form", "", "clarify-form");
        const context = element("input");
        context.required = true;
        context.maxLength = 10000;
        context.placeholder = "输入补充信息";
        context.setAttribute("aria-label", "补充任务信息");
        form.append(context, element("button", "回复澄清", "primary"));
        form.addEventListener("submit", event => {
          event.preventDefault();
          action(async () => {
            await api("clarify", {root_id: state.active, graph_id: currentGroup()?.graph_id,
              task_id: task.task_id, event_seq: task.result_seq, context: context.value});
            await reloadTasks();
            note("补充信息已提交。");
          });
        });
        row.append(form);
      }
    } else if (task.result) {
      row.append(element("pre", task.result.output || task.result.reason || task.result.question ||
        task.result.subtask_results?.map(item => item.child_id + " · " + item.content.output).join("\n") || ""));
      const button = element("button", "确认回包", "quiet");
      button.type = "button";
      button.addEventListener("click", () => action(async () => {
        await api("ack", {root_id: state.active, graph_id: currentGroup()?.graph_id, task_id: task.task_id});
        button.disabled = true;
        note("已确认回包");
      }));
      row.append(button);
    }
    list.append(row);
  }
}

async function reloadTasks() {
  const root = state.active;
  if (!root) return;
  const generation = boardPanel.generation();
  const result = await api("tasks?root_id=" + encodeURIComponent(root));
  if (generation !== boardPanel.generation() || root !== state.active) return;
  void boardPanel.refresh();
  if (JSON.stringify(state.posts) !== JSON.stringify(result.posts)) {
    state.posts = result.posts || [];
    renderGraphPosts();
    if (currentGroup()?.graph_id) graphTopics();
  }
  if (JSON.stringify(state.tasks) !== JSON.stringify(result.tasks)) {
    state.tasks = result.tasks;
    renderTasks();
    if (state.topology !== "tree") {
      graphTopics();
      drawGraph();
    }
  }
}

function renderHistory() {
  const list = get("history-results");
  const more = get("history-more");
  list.replaceChildren();
  for (const card of history.rows.values()) {
    const row = element("div", "", "external-entry");
    const button = element("button", "", "quiet outline");
    if (history.harness.startsWith("alap:")) {
      const {id, instance_id} = card.alapSource;
      button.type = "button";
      button.textContent = card.selected ? "移出侧栏" : "接入侧栏";
      button.onclick = async () => {
        button.disabled = true;
        const status = get("history-status");
        try {
          const selected = !card.selected;
          await api("adapters", {action:"select", id, instance_id, native_session_id:card.native_session_id, selected});
          card.selected = selected;
          button.textContent = selected ? "移出侧栏" : "接入侧栏";
          status.textContent = selected ? "正在连接原会话…" : "已移出侧栏";
          for (let i=0; i<12; i++) {
            await loadExternal();
            if (!selected) break;
            if ([...state.external.values()].some(n => n.backend === "alap:" + id &&
                n.native_session_id === card.native_session_id && n.instance_id === instance_id)) {
              status.textContent = "已接入，请在侧栏勾选并保存绑定。";
              break;
            }
            if (i === 11) status.textContent = "选择已保存，等待适配器连接。请稍后刷新外部节点。";
            else await new Promise(resolve => setTimeout(resolve, 500));
          }
        } catch (err) { status.textContent = err.message; }
        finally { button.disabled = false; }
      };
      row.append(historyDetails(card), button);
      list.append(row);
      continue;
    }
    const key = favoriteKey(history.harness, card.native_session_id);
    const harness = history.harness;
    const update = () => {
      const added = state.favorites.has(key);
      button.textContent = added ? "取消常用" : "加入侧栏";
      button.setAttribute("aria-pressed", String(added));
      button.setAttribute("aria-label", button.textContent + " " + (card.title || card.preview || card.native_session_id));
    };
    button.type = "button";
    update();
    button.addEventListener("click", () => {
      setFavorite(harness, card, !state.favorites.has(key));
      update();
    });
    row.append(historyDetails(card), button);
    list.append(row);
  }
  more.hidden = !history.cursor;
  more.disabled = history.loading;
}

async function loadHistory(more = false) {
  const request = ++history.request;
  if (!more) {
    history.harness = get("history-harness").value;
    history.search = get("history-query").value.trim();
    history.rows.clear();
    history.cursor = null;
    renderHistory();
  }
  history.loading = true;
  get("history-more").disabled = true;
  const status = get("history-status");
  status.textContent = "正在读取历史会话…";
  const query = new URLSearchParams({harness: history.harness});
  if (history.search) query.set("search", history.search);
  if (more && history.cursor) query.set("cursor", history.cursor);
  try {
    if (history.harness.startsWith("alap:")) {
      const {instances} = await api("adapters");
      if (request !== history.request) return;
      const id = history.harness.slice(5);
      const sources = instances.filter(i => i.id === id);
      for (const source of sources) {
        for (const card of source.sessions) {
          if (!(card.title + " " + (card.workspace || "")).toLowerCase().includes(history.search.toLowerCase())) continue;
          history.rows.set(JSON.stringify([source.instance_id,card.native_session_id]), {
            ...card, alapSource:{id, instance_id:source.instance_id}, updated_at:card.updated_at_ms/1000,
            title:sources.length > 1 ? source.instance_id + " · " + card.title : card.title
          });
        }
      }
      status.textContent = sources.some(i => i.online) ? "找到 " + history.rows.size + " 条会话，接入后可在侧栏绑定。" :
        "正在等待适配器上报，请稍后点击搜索刷新，或在第三方适配器中检查连接。";
      return;
    }
    const result = await api("history?" + query);
    if (request !== history.request) return;
    for (const card of result.sessions) history.rows.set(card.native_session_id, card);
    history.cursor = result.next_cursor;
    status.textContent = history.rows.size ? `已显示 ${history.rows.size} 条历史会话` : "没有找到符合条件的会话。";
  } catch (error) {
    if (request === history.request) status.textContent = error.message;
  } finally {
    if (request === history.request) {
      history.loading = false;
      renderHistory();
    }
  }
}

async function loadExternal() {
  try {
    const {sessions, names = {}} = await api("external-sessions");
    nodeNames.clear();
    for (const [key, label] of Object.entries(names)) nodeNames.set(key, label);
    renderThreads();
    state.external = new Map(sessions.map(node => [externalPrefix + node.session_id, node]));
    renderExternal();
    renderDshDesktop();
    drawTree();
  } catch {
    get("opencode-sessions").replaceChildren(placeholder("无法读取 OpenCode 会话。"));
    get("external-sessions").replaceChildren(placeholder("无法读取外部节点列表。请确认已启动新版 Tree 服务。"));
  }
}

let refreshingTitles = false;
async function refreshTitles() {
  if (refreshingTitles) return;
  refreshingTitles = true;
  let changed = false;
  try {
    const members = state.groups.flatMap(group => group.members);
    await Promise.allSettled(["codex", "dsh", "opencode"].map(async harness => {
      const ids = new Set(favorites(harness).map(card => card.native_session_id));
      for (const member of members) {
        if (harness === "codex" && member.thread_id) ids.add(member.thread_id);
        const node = state.external.get(memberKey(member));
        if (node?.native_session_id && node.backend === (harness === "dsh" ? "deepseek-harness" : harness)) {
          ids.add(node.native_session_id);
        }
      }
      const pending = [...ids];
      for (let i = 0; i < pending.length; i += 32) {
        const query = new URLSearchParams({harness});
        for (const id of pending.slice(i, i + 32)) query.append("native_session_id", id);
        const {titles} = await api("session-titles?" + query);
        for (const [id, name] of Object.entries(titles)) {
          const key = favoriteKey(harness, id);
          if (nativeTitles.get(key) !== name) {
            nativeTitles.set(key, name);
            changed = true;
          }
        }
      }
    }));
    if (changed) {
      renderGroups();
      renderThreads();
      renderExternal();
      renderEditor();
      renderTasks();
    }
  } finally {
    refreshingTitles = false;
  }
}

let dshRequest = 0;
async function loadDshDesktop() {
  const request = ++dshRequest;
  const ids = [...dshSidebarCards().keys()];
  const pending = [];
  for (let offset = 0; offset < ids.length; offset += 40) {
    const query = new URLSearchParams(ids.slice(offset, offset + 40).map(id => ["native_session_id", id]));
    pending.push(api("dsh-desktop-sessions?" + query));
  }
  try {
    const sessions = (await Promise.all(pending)).flatMap(page => page.sessions);
    if (request !== dshRequest) return;
    if (JSON.stringify(state.dshDesktop) !== JSON.stringify(sessions)) {
      state.dshDesktop = sessions;
      renderDshDesktop();
      renderExternal();
    }
  } catch {
    if (request === dshRequest && !state.dshDesktop.length) renderDshDesktop();
  }
}

async function action(work) {
  if (state.busy) return;
  state.busy = true;
  renderEditor();
  try {
    await work();
  } catch (error) {
    note(error.message, true);
  } finally {
    state.busy = false;
    renderEditor();
  }
}

get("new-group").addEventListener("click", () => openGroup(null));
get("reload-group").addEventListener("click", () => action(async () => {
  const previous = currentGroup();
  state.groups = (await api("groups")).groups;
  openGroup(state.groups.find(group => (previous?.graph_id && group.graph_id === previous.graph_id) ||
    group.root_id === state.active || group.members.some(node => node.session_id === state.active)) || null);
}));
get("mode-tree").addEventListener("click", () => changeMode("tree"));
get("edge-source").addEventListener("change", () => {
  graphEditor.from = get("edge-source").value;
  graphEditor.feedback = "";
  renderEditor();
});
for (const id of ["edge-target", "edge-kind"]) {
  get(id).addEventListener("change", () => {
    graphEditor.feedback = "";
    renderEditor();
  });
}
get("edge-apply").addEventListener("click", () => {
  editConnection(get("edge-source").value, get("edge-target").value,
    state.topology === "hybrid" ? get("edge-kind").value : "peer");
});
get("mode-hybrid").addEventListener("click", () => changeMode("hybrid"));
get("mode-graph").addEventListener("click", () => changeMode("graph"));
get("graph-admin").addEventListener("change", event => {
  graphEditor.manager = event.target.value;
  renderEditor();
});
get("reset-layout").addEventListener("click", () => {
  graphEditor.positions.clear();
  graphEditor.from = "";
  savePositions();
  drawGraph();
});
for (const field of ["sender", "operation"]) {
  get(field).addEventListener("change", () => graphRecipientOptions(currentGroup()));
}
get("refresh-external").addEventListener("click", async () => {
  await loadExternal();
  await Promise.all([loadDshDesktop(), refreshTitles()]);
});
get("open-history").addEventListener("click", async () => {
  get("history-dialog").showModal();
  const select = get("history-harness");
  try {
    const {manifests} = await api("adapters");
    const previous = select.value;
    for (const option of [...select.options]) if (option.value.startsWith("alap:")) option.remove();
    for (const manifest of manifests) {
      if (manifest.capabilities.session_discovery) select.add(new Option(manifest.name, "alap:" + manifest.id));
    }
    if ([...select.options].some(o => o.value === previous)) select.value = previous;
  } catch (err) { note(err.message, true); }
  void loadHistory();
});
get("history-harness").addEventListener("change", () => loadHistory());
get("history-more").addEventListener("click", () => loadHistory(true));
get("history-search").addEventListener("submit", event => {
  event.preventDefault();
  void loadHistory();
});
get("root").addEventListener("change", event => {
  const previous = state.root;
  state.root = event.target.value;
  if (state.layout === "custom" && previous !== state.root) {
    state.links.delete(state.root);
    if (previous) state.links.set(previous, state.root);
  }
  renderEditor();
});
get("layout").addEventListener("change", event => {
  if (state.topology !== "tree") {
    graphEditor.from = "";
    if (event.target.value === "custom") graphEditor.edges = previewEdges();
  } else if (event.target.value === "custom") {
    state.links = new Map(diagramLinks().map(link => [link.child_id, link.parent_id]));
  }
  state.layout = event.target.value;
  renderEditor();
});
get("root-owner").addEventListener("change", event => {
  state.desktopRoot = event.target.value === "desktop";
});
get("children-owner").addEventListener("change", event => {
  state.desktopChildren = event.target.value === "desktop";
  renderEditor();
});
get("save-group").addEventListener("click", () => action(async () => {
  const graph = state.topology !== "tree";
  const nodes = graph ? state.selected : orderedThreads();
  const positions = new Map(graphEditor.positions);
  const launch = [...state.dshToStart].filter(id => nodes.includes(externalPrefix + id));
  const saved = await api("groups", {
    topology: state.topology, group_id: state.active, member_order: nodes,
    edges: graph && state.layout === "custom" ? graphEditor.edges.filter(edge => !edge.directed) : [],
    manager: graph && graphEditor.manager ? graphEditor.manager : null,
    root_key: state.root, root_thread: isExternal(state.root) ? undefined : state.root,
    threads: nodes.filter(key => !isExternal(key)), template: state.layout,
    external_session_ids: nodes.filter(isExternal).map(key => key.slice(externalPrefix.length)),
    desktop_root: state.desktopRoot,
    desktop_children: state.desktopChildren,
    links: state.topology === "hybrid" ? graphEditor.edges.filter(edge => edge.directed)
      .map(edge => ({parent_id: edge.source_id, child_id: edge.target_id})) :
      !graph && state.layout === "custom" ? diagramLinks() : [],
    revision: currentGroup()?.revision ?? null,
  });
  state.groups = (await api("groups")).groups;
  openGroup(saved);
  if (graph) {
    graphEditor.positions = positions;
    savePositions();
    drawGraph();
  }
  const started = await Promise.allSettled(launch.map(id => api("external-sessions/start", {session_id: id})));
  await Promise.all([loadExternal(), loadDshDesktop()]);
  const failure = started.find(result => result.status === "rejected");
  note(failure ? "已保存绑定。启动 DeepSeek 适配器失败：" + failure.reason.message : "已保存绑定", Boolean(failure));
}));
get("unlink").addEventListener("click", () => {
  if (!window.confirm("解除本组绑定？尚未领取的委托将取消。")) return;
  action(async () => {
    await api("unlink", {root_id: state.active, revision: currentGroup().revision});
    state.groups = (await api("groups")).groups;
    openGroup(state.groups[0] || null);
    note("已解除协作组");
  });
});
function syncAccess() {
  const group = currentGroup();
  const source = group?.graph_id ? get("sender").value : group?.root_id;
  const read = boardPanel.access(source,get("destination").value)==="read";
  get("workspace-access").disabled = read;
  if (read) {
    get("workspace-access").value = "read";
    get("write-field").hidden = true;
  }
}
function resetWorkspace() {
  get("workspace-access").value = "write";
  get("write-field").hidden = false;
  get("workspace-files").open = false;
  get("read-files").value = get("write-files").value = "";
  syncAccess();
}
function workspaceFields() {
  const fields = {workspace_access: get("workspace-access").value};
  for (const kind of fields.workspace_access === "read" ? ["read"] : ["read", "write"]) {
    const files = get(kind + "-files").value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
    if (files.length) fields[kind + "_files"] = files;
  }
  return fields;
}
get("workspace-access").addEventListener("change", () => {
  get("write-field").hidden = get("workspace-access").value === "read";
  get("write-files").value = "";
});
for (const id of ["sender", "operation"]) get(id).addEventListener("change", resetWorkspace);
get("destination").addEventListener("change", event => {
  resetWorkspace();
  if (currentGroup()?.graph_id) return;
  get("workspace-field").hidden = event.target.value === "root" || event.target.value.startsWith(messagePrefix);
  get("send-task").textContent = event.target.value.startsWith(messagePrefix) ? "消息入队" : "发出委托";
});
get("dispatch").addEventListener("submit", event => {
  event.preventDefault();
  if (get("dispatch").hidden || get("send-task").disabled) return;
  action(async () => {
    const destination = get("destination").value;
    const group = currentGroup();
    if (group?.graph_id) {
      const operation = get("operation").value;
      const sender = get("sender").value;
      const payload = {root_id: state.active, revision: group.revision, graph_id: group.graph_id,
        instruction: get("instruction").value, request_id: crypto.randomUUID()};
      if (operation === "request") {
        Object.assign(payload, workspaceFields());
        if (get("stage-budget").value) payload.stage_timeout_seconds = get("stage-budget").valueAsNumber;
        if (get("task-budget").value) payload.task_timeout_seconds = get("task-budget").valueAsNumber;
      } else if (operation !== "prompt" && get("graph-topic").value) {
        payload.topic_id = get("graph-topic").value;
      }
      if (operation === "prompt") {
        await api("session-message", {...payload, session_id: sender, use_skill: true});
        note("已将协作要求加入 Codex 原会话队列。");
      } else {
        const receipt = await api("tasks", {...payload, operation, sender_id: sender,
          peer_id: operation === "broadcast" ? undefined : destination});
        note(operation === "request" ? "协作请求已入队 · " + receipt.tasks[0].task_id :
          "消息已进入 " + receipt.recipients.length + " 个收件箱。");
      }
      resetWorkspace();
      get("instruction").value = "";
      await reloadTasks();
      return;
    }
    const direct = destination.startsWith(messagePrefix);
    const toRoot = destination === "root";
    const receiver = direct ? {session_id: destination.slice(messagePrefix.length)} : {child_id: destination};
    const sent = await api(direct ? "session-message" : toRoot ? "root-message" : "tasks", {
      root_id: state.active, ...receiver, instruction: get("instruction").value,
      ...(direct || toRoot ? {} : workspaceFields()),
      revision: currentGroup()?.revision, request_id: crypto.randomUUID(),
    });
    get("instruction").value = "";
    resetWorkspace();
    note(direct || toRoot ? "消息已加入原会话队列" : "任务已入队 · " + sent.task_id);
    await reloadTasks();
  });
});

loadFavorites();
renderGroups();
renderThreads();
renderExternal();
boardPanel.init();
renderEditor();
renderTasks();
const initialGroups = api("groups").then(({groups}) => {
  state.groups = groups;
  openGroup(groups[0] || null);
}).catch(error => note(error.message, true));
void Promise.all([initialGroups, loadExternal().then(loadDshDesktop)]).then(refreshTitles);
setInterval(() => {
  if (!state.busy && !document.hidden) void refreshTitles();
}, 15000);
setInterval(async () => {
  if (state.busy || document.hidden) return;
  await loadDshDesktop();
  if (!state.active) return;
  try {
    const requestedGroup = state.active;
    const latest = (await api("groups")).groups;
    if (requestedGroup !== state.active || state.busy) return;
    const current = latest.find(group => group.root_id === state.active);
    const group = currentGroup();
    // Preserve an in-progress topology edit until its save is accepted.
    if (current && current.revision === group?.revision && current.graph_id === group?.graph_id) {
      state.groups = latest;
      if (Boolean(current.strict) !== Boolean(group.strict)) renderEditor();
      renderRecovery(current, graphChanged(current) || state.stale);
      if (!get("tree").contains(document.activeElement)) drawTree();
    } else if (group && !state.stale) {
      state.stale = true;
      renderEditor();
      note("协作组已更新。点击「重新载入」查看最新连接。", true);
    }
    if (state.stale) return;
    await reloadTasks();
  } catch {
  }
}, 3000);

let adapterRequest = 0;
async function refreshAdapters() {
  const request = ++adapterRequest;
  const {manifests, connections, instances} = await api("adapters");
  if (request !== adapterRequest) return;
  const list = get("adapter-list");
  list.replaceChildren();
  if (!manifests.length && !connections.length) list.append(element("p", "尚未登记第三方适配器。"));
  for (const m of manifests) {
    const row = element("div", "", "adapter-row");
    const count = instances.filter(i => i.id === m.id && i.online).length;
    row.append(element("span", m.name + " · " + m.version + (m.capabilities.session_discovery ? " · 在线实例 " + count : "")));
    const remove = element("button", "移除", "quiet");
    remove.type = "button";
    remove.onclick = () => action(async () => {
      if (!confirm("移除 " + m.name + " 的声明？此操作不会卸载本机插件。")) return;
      await api("adapters", {action:"forget", id:m.id});
      await refreshAdapters();
    });
    row.append(remove);
    list.append(row);
  }
  for (const c of connections) {
    list.append(element("p", [c.name, c.title, c.state, c.matches ? "" : "声明不一致"].filter(Boolean).join(" · ")));
  }
}

get("adapter-settings").addEventListener("toggle", e => {
  if (e.target.open) refreshAdapters().catch(error => note(error.message, true));
});
get("adapter-refresh").onclick = () => action(refreshAdapters);
get("adapter-file").onchange = e => {
  const file = e.target.files[0];
  e.target.value = "";
  if (!file) return;
  void action(async () => {
    if (file.size > 65536) throw new Error("适配器声明不能超过 64 KiB");
    const manifest = JSON.parse(await file.text());
    await api("adapters", {action:"import", manifest});
    await refreshAdapters();
    note("声明已登记。请在对应客户端启动适配器。");
  });
};
