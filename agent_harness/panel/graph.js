"use strict";

// Editing hierarchical and peer connections. Member keys are native
// thread IDs or external:session IDs until the server translates them on save.
const graphLayouts = {mesh: "全连接", ring: "环形 · 按选择顺序", custom: "自定义连接"};
const treeLayouts = {star: "星型 · 直接分派", chain: "链型 · 逐级分派", custom: "自定义父子关系"};
const graphEditor = {edges: [], from: "", positions: new Map(), manager: "", dragging: false};

function edgeBetween(edge, a, b) {
  return (edge.source_id === a && edge.target_id === b) || (edge.source_id === b && edge.target_id === a);
}

function neighbors(edges, key) {
  const ids = new Set();
  for (const edge of edges) {
    if (edge.source_id === key) ids.add(edge.target_id);
    if (edge.target_id === key) ids.add(edge.source_id);
  }
  return ids;
}

function previewEdges() {
  const nodes = state.selected;
  if (state.layout === "custom") return graphEditor.edges;
  const edges = [];
  for (let i = 0; i < nodes.length; i++) {
    for (let j = i + 1; j < nodes.length; j++) {
      if (state.layout === "mesh" || j === i + 1 || (i === 0 && j === nodes.length - 1)) {
        edges.push({source_id: nodes[i], target_id: nodes[j]});
      }
    }
  }
  return edges;
}

function resetGraphEditor(group) {
  graphEditor.feedback = "";
  graphEditor.dragging = false;
  get("edge-review").open = false;
  const keys = new Map(group?.members.map(member => [member.session_id, memberKey(member)]));
  graphEditor.edges = (group?.edges || []).map(edge => ({
    source_id: keys.get(edge.source_id), target_id: keys.get(edge.target_id),
  }));
  if (group?.topology === "hybrid") {
    for (const link of group.links) graphEditor.edges.push({
      source_id: keys.get(link.parent_id), target_id: keys.get(link.child_id), directed: true,
    });
  }
  graphEditor.manager = keys.get(group?.manager_id) || "";
  graphEditor.from = "";
  graphEditor.positions.clear();
  if (group?.graph_id) {
    try {
      const saved = JSON.parse(localStorage.getItem("graph-positions." + group.graph_id) || "[]");
      for (const [key, point] of saved) {
        if (state.selected.includes(key) && Number.isFinite(point.x) && Number.isFinite(point.y)) {
          graphEditor.positions.set(key, point);
        }
      }
    } catch { /* An invalid local layout can always be regenerated. */ }
  }
}

function savePositions() {
  const id = currentGroup()?.graph_id;
  if (!id) return;
  try {
    localStorage.setItem("graph-positions." + id, JSON.stringify([...graphEditor.positions]));
  } catch { /* Keep the layout for the current edit if browser storage is unavailable. */ }
}

function changeMode(mode) {
  if (state.busy || state.topology === mode) return;
  if (mode === "hybrid") {
    graphEditor.edges = state.topology === "tree" ? diagramLinks().map(link => ({
      source_id: link.parent_id, target_id: link.child_id, directed: true,
    })) : previewEdges();
  } else if (mode === "graph") {
    graphEditor.edges = [];
  }
  graphEditor.feedback = "";
  state.topology = mode;
  state.layout = mode === "hybrid" ? "custom" : mode === "graph" ? "mesh" : "star";
  graphEditor.from = "";
  state.root = state.selected[0] || "";
  if (mode === "tree" && currentGroup() && !currentGroup().graph_id) {
    const root = memberKey(currentGroup().members.find(node => node.session_id === state.active));
    if (root && !state.selected.includes(root)) state.selected.unshift(root);
    state.root = root || "";
  }
  renderEditor();
  renderThreads();
  renderExternal();
}

function graphNodePosition(index, count) {
  if (count === 1) return {x: 50, y: 50};
  if (count > 8) {
    const cols = 3;
    const row = Math.floor(index / cols);
    const col = index % cols;
    return {x: ((row % 2 ? cols - 1 - col : col) + 0.5) * 100 / cols,
            y: (row + 0.5) * 100 / Math.ceil(count / cols)};
  }
  const angle = Math.PI * 2 * index / count - (count === 2 ? 0 : Math.PI / 2);
  return {x: 50 + 34 * Math.cos(angle), y: 50 + 34 * Math.sin(angle)};
}

function hasAncestor(parents, node, ancestor) {
  const seen = new Set();
  while (parents.has(node) && !seen.has(node)) {
    seen.add(node);
    node = parents.get(node);
    if (node === ancestor) return true;
  }
  return false;
}

function edgeLabel(edge) {
  return title(edge.source_id) + (edge.directed ? " → " : " ↔ ") + title(edge.target_id);
}

function renderEdgeControls() {
  const hybrid = state.topology === "hybrid";
  const source = get("edge-source"), target = get("edge-target");
  const start = graphEditor.from || source.value;
  const end = target.value;
  const locked = state.busy || state.stale;
  source.replaceChildren();
  target.replaceChildren();
  for (const key of state.selected) option(source, key, title(key));
  if (state.selected.includes(start)) source.value = start;
  for (const key of state.selected) {
    if (key !== source.value) option(target, key, title(key));
  }
  if (end !== source.value && state.selected.includes(end)) target.value = end;
  source.disabled = target.disabled = locked || state.selected.length < 2;
  const edges = previewEdges();
  const existing = edges.find(edge => edgeBetween(edge, source.value, target.value));
  const kind = hybrid ? get("edge-kind").value : "peer";
  const apply = get("edge-apply");
  apply.textContent = kind === "remove" || (!hybrid && existing) ? "移除连接" :
    kind === "directed" ? "设置上级" : "建立平级连接";
  apply.disabled = source.disabled || (kind === "remove" && !existing);
  get("edge-feedback").textContent = graphEditor.feedback || "";
  get("edge-feedback").classList.toggle("invalid", Boolean(graphEditor.error));
  const list = get("edge-list");
  list.replaceChildren();
  if (!edges.length) list.append(element("p", "暂无连接", "muted"));
  for (const edge of edges) {
    const row = element("div", "", "edge-row");
    row.append(element("span", edgeLabel(edge)));
    const add = (label, kind, reverse = false) => {
      const button = element("button", label, "quiet outline");
      button.type = "button";
      button.disabled = locked;
      button.addEventListener("click", () => editConnection(
        reverse ? edge.target_id : edge.source_id, reverse ? edge.source_id : edge.target_id, kind));
      row.append(button);
    };
    if (hybrid && edge.directed) {
      add("反向", "directed", true);
      add("改平级", "peer");
    }
    add("移除", "remove");
    list.append(row);
  }
}

function editConnection(source, target, kind) {
  if (state.busy || state.stale || !source || !target || source === target) return;
  const previous = previewEdges();
  const existing = previous.find(edge => edgeBetween(edge, source, target));
  if (state.topology === "graph" && existing) kind = "remove";
  const replaced = kind === "directed" && previous.find(edge =>
    edge.directed && edge.target_id === target && edge.source_id !== source);
  const edges = previous.filter(edge => edge !== existing && edge !== replaced);
  const next = {source_id: source, target_id: target};
  if (kind === "directed") next.directed = true;
  if (kind !== "remove") edges.push(next);
  const parents = new Map(edges.filter(edge => edge.directed).map(edge => [edge.target_id, edge.source_id]));
  const cycle = kind === "directed" && hasAncestor(parents, source, target);
  const conflict = edges.find(edge => !edge.directed &&
    (hasAncestor(parents, edge.source_id, edge.target_id) || hasAncestor(parents, edge.target_id, edge.source_id)));
  graphEditor.from = "";
  graphEditor.error = Boolean(cycle || conflict);
  if (cycle) graphEditor.feedback = "未修改。新上级是该节点的后代，会形成层级环。";
  else if (conflict) graphEditor.feedback = "未修改。祖先与后代不能平级，请先调整 " + edgeLabel(conflict);
  else if (kind === "remove" && !existing) graphEditor.feedback = "两节点之间没有连接。";
  else {
    state.layout = "custom";
    graphEditor.edges = edges;
    graphEditor.feedback = (kind === "remove" ? "已移除 " + edgeLabel(existing) :
      "已设置 " + edgeLabel(next) + (replaced ? "，已替换原上级「" + title(replaced.source_id) + "」" : "")) +
      "。点击「保存绑定」生效。";
  }
  renderEditor();
}

function toggleEdge(key) {
  if (state.busy || state.stale) return;
  if (!graphEditor.from || graphEditor.from === key) {
    graphEditor.from = graphEditor.from ? "" : key;
    graphEditor.feedback = "";
    renderEditor();
  } else {
    editConnection(graphEditor.from, key, state.topology === "hybrid" ? get("edge-kind").value : "peer");
  }
  const index = state.selected.indexOf(key);
  get("tree").querySelectorAll(".peer-node")[index]?.focus({preventScroll: true});
}

function drawGraph() {
  if (graphEditor.dragging) return;
  const canvas = get("tree");
  const nodes = state.selected;
  const edges = previewEdges();
  const group = currentGroup();
  const focus = graphEditor.from;
  const adjacent = neighbors(edges, focus);
  const seen = new Set(edges.flatMap(edge => [edge.source_id, edge.target_id]));
  const count = nodes.length - seen.size;
  get("edge-count").textContent = nodes.length + " 个节点 · " + edges.length + " 条双向连接" +
    (count ? " · " + count + " 个未连接" : "");
  get("graph-hint").textContent = focus
    ? "已选「" + title(focus) + "」。点击另一节点添加或移除连接，再点本节点取消。"
    : "拖动节点调整位置。依次点击两个节点即可添加或移除连接，保存后生效。";
  const hybrid = state.topology === "hybrid";
  if (hybrid) {
    const n = edges.filter(edge => edge.directed).length;
    get("edge-count").textContent = nodes.length + " 个节点 · " + n + " 条层级边 · " + (edges.length - n) + " 条平级边";
    get("graph-hint").textContent = (focus ? "已选「" + title(focus) + "」，请选择另一节点。" : "拖动只改变位置。选择起点和终点后点击按钮，或依次点击两个节点。") +
      "橙色箭头指向下级，绿色双箭头表示平级。同一对节点再次连接会替换旧关系。";
  }
  canvas.replaceChildren();
  if (!nodes.length) {
    canvas.append(placeholder("从侧栏选择至少两个会话，可跨 Harness 连接。"));
    return;
  }
  const map = element("div", "", "graph-map");
  const height = nodes.length > 8 ? Math.ceil(nodes.length / 3) * 128 :
    nodes.length >= 6 ? 500 : nodes.length > 2 ? 342 : 210;
  map.style.height = height + "px";
  if (nodes.length > 5) map.style.minWidth = "600px";
  const svgNS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(svgNS, "svg");
  svg.setAttribute("aria-hidden", "true");
  map.append(svg);
  const points = new Map();
  const memberIds = new Map(group?.members.map(node => [memberKey(node), node.session_id]));
  nodes.forEach((key, index) => points.set(key, graphEditor.positions.get(key) || graphNodePosition(index, nodes.length)));
  const lines = edges.map(edge => {
    const line = document.createElementNS(svgNS, "line");
    const {source_id: a, target_id: b} = edge;
    if (edges.length > 18) line.classList.add("dense");
    if (focus && (a === focus || b === focus)) line.classList.add("emphasis");
    const aId = memberIds.get(a), bId = memberIds.get(b);
    if (state.tasks.some(task => task.status === "running" &&
        ((task.parent_id === aId && task.child_id === bId) || (task.parent_id === bId && task.child_id === aId)))) {
      line.classList.add("running");
    }
    svg.append(line);
    let arrow;
    if (hybrid) {
      arrow = document.createElementNS(svgNS, "text");
      arrow.setAttribute("text-anchor", "middle");
      arrow.setAttribute("dominant-baseline", "central");
      arrow.textContent = edge.directed ? "➤" : "↔";
      if (edge.directed) {
        line.classList.add("directed");
        arrow.classList.add("directed");
      }
      svg.append(arrow);
    }
    return {line, a, b, arrow};
  });
  function drawLines() {
    for (const {line, a, b, arrow} of lines) {
      if (arrow) {
        const start = points.get(a), end = points.get(b);
        const dx = (end.x - start.x) * svg.clientWidth, dy = (end.y - start.y) * svg.clientHeight;
        arrow.setAttribute("x", (start.x + end.x) / 2 + "%");
        arrow.setAttribute("y", (start.y + end.y) / 2 + "%");
        arrow.setAttribute("rotate", Math.atan2(dy, dx) * 180 / Math.PI);
      }
      line.setAttribute("x1", points.get(a).x + "%");
      line.setAttribute("y1", points.get(a).y + "%");
      line.setAttribute("x2", points.get(b).x + "%");
      line.setAttribute("y2", points.get(b).y + "%");
    }
  }
  drawLines();
  for (const key of nodes) {
    const member = group?.members.find(node => memberKey(node) === key);
    const work = member?.work || {};
    const status = work.suspended ? "已暂停" : work.taken_over ? "已接管" : work.overdue ? "软超时" : work.running ? "执行中" : work.buffered ? "待回传" : work.waiting_subtask ?
      "等待更新" : work.queued || work.resumable ? "排队中" : member?.connection.state;
    const node = element("button", "", "peer-node");
    node.type = "button";
    node.disabled = state.busy;
    node.classList.toggle("busy", Boolean(work.running || work.overdue || work.buffered));
    node.classList.toggle("isolated", !seen.has(key));
    node.setAttribute("aria-pressed", String(key === focus));
    const hint = focus && key !== focus ? hybrid ? get("edge-kind").selectedOptions[0].textContent : (adjacent.has(key) ? "点击断开" : "点击连接") :
      (key === graphEditor.manager ? "可改图" : "");
    const detail = [status, hint].filter(Boolean).join(" · ");
    node.append(element("strong", title(key)));
    if (detail) node.append(element("small", detail));
    node.title = [title(key), member?.connection.error, memberIds.get(key)].filter(Boolean).join("\n");
    const position = () => {
      node.style.left = points.get(key).x + "%";
      node.style.top = points.get(key).y + "%";
    };
    position();
    let start = null;
    let moved = false;
    node.addEventListener("pointerdown", event => {
      if (event.button !== 0 || !event.isPrimary) return;
      start = {x: event.clientX, y: event.clientY, point: points.get(key)};
      moved = false;
      graphEditor.dragging = true;
      node.setPointerCapture(event.pointerId);
    });
    node.addEventListener("pointermove", event => {
      if (!start || !event.isPrimary) return;
      const dx = event.clientX - start.x, dy = event.clientY - start.y;
      if (!moved && Math.hypot(dx, dy) < 5) return;
      moved = true;
      const bound = (value, margin) => Math.max(margin, Math.min(100 - margin, value));
      const point = {
        x: bound(start.point.x + dx * 100 / map.clientWidth, 50 * node.offsetWidth / map.clientWidth),
        y: bound(start.point.y + dy * 100 / map.clientHeight, 50 * node.offsetHeight / map.clientHeight),
      };
      points.set(key, point);
      graphEditor.positions.set(key, point);
      position();
      drawLines();
    });
    node.addEventListener("lostpointercapture", () => {
      start = null;
      graphEditor.dragging = false;
      if (moved) savePositions();
    });
    node.addEventListener("click", event => {
      if (!moved || event.detail === 0) toggleEdge(key);
    });
    map.append(node);
  }
  canvas.append(map);
  if (hybrid) drawLines();
}

function graphChanged(group) {
  if (!group) return false;
  if (state.topology !== group.topology) return true;
  if (!group.graph_id) return false;
  const keys = new Map(group.members.map(member => [member.session_id, memberKey(member)]));
  if (state.layout !== group.template || state.desktopChildren !== group.desktop_children ||
      graphEditor.manager !== (keys.get(group.manager_id) || "") ||
      state.selected.length !== group.members.length ||
      group.members.some((member, index) => memberKey(member) !== state.selected[index])) return true;
  if (state.layout !== "custom") return false;
  const edges = graphEditor.edges.filter(edge => !edge.directed);
  const directed = graphEditor.edges.filter(edge => edge.directed);
  if (directed.length !== group.links.length || group.links.some(link => !directed.some(edge =>
    edge.source_id === keys.get(link.parent_id) && edge.target_id === keys.get(link.child_id)))) return true;
  return edges.length !== group.edges.length || group.edges.some(edge =>
    !edges.some(other => edgeBetween(other, keys.get(edge.source_id), keys.get(edge.target_id))));
}

function graphTopics() {
  const sender = get("sender").value;
  const topics = new Map();
  for (const item of state.tasks) {
    if (item.topic_id && [item.parent_id, item.child_id].includes(sender) && !topics.has(item.topic_id)) {
      topics.set(item.topic_id, graphMemberLabel(item.parent_id) + " → " + graphMemberLabel(item.child_id));
    }
  }
  for (const item of state.posts) {
    if ([item.sender_id, item.recipient_id].includes(sender) && !topics.has(item.topic_id)) {
      topics.set(item.topic_id, graphMemberLabel(item.sender_id) + " → " + graphMemberLabel(item.recipient_id));
    }
  }
  const picker = get("graph-topic");
  const selected = picker.value;
  picker.replaceChildren();
  option(picker, "", "新话题 · 仅投递到收件箱");
  for (const [id, label] of topics) option(picker, id, id.slice(-8) + " · " + label);
  if (topics.has(selected)) picker.value = selected;
}

function graphRecipientOptions(group) {
  if (!group?.graph_id) return;
  const sender = get("sender");
  const previous = sender.value;
  const broadcast = get("operation").querySelector('[value="broadcast"]');
  broadcast.disabled = Boolean(group.strict);
  if (broadcast.disabled && broadcast.selected) get("operation").value = "message";
  const operation = get("operation").value;
  const prompt = operation === "prompt";
  const budget = operation === "request";
  get("graph-budgets").hidden = !budget;
  for (const id of ["stage-budget", "task-budget"]) get(id).disabled = !budget;
  get("graph-topic-field").hidden = prompt || budget;
  const members = group.members.filter(node => !prompt || node.thread_id);
  sender.replaceChildren();
  for (const member of members) option(sender, member.session_id, title(memberKey(member)));
  if (members.some(node => node.session_id === previous)) sender.value = previous;
  const peers = budget && !boardPanel.peerTasks() ? new Set() : neighbors(group.edges, sender.value);
  for (const link of group.links) {
    if (link.parent_id === sender.value) peers.add(link.child_id);
    if (!budget && link.child_id === sender.value) peers.add(link.parent_id);
  }
  const target = get("destination");
  const old = target.value;
  target.replaceChildren();
  for (const member of group.members) {
    if (budget && boardPanel.access(sender.value,member.session_id)==="exchange") peers.delete(member.session_id);
    if (peers.has(member.session_id)) option(target, member.session_id, title(memberKey(member)));
  }
  if (peers.has(old)) target.value = old;
  syncAccess();
  const singleTarget = prompt || operation === "broadcast";
  get("destination-field").hidden = singleTarget;
  get("dispatch").classList.toggle("single-target", singleTarget);
  get("destination-label").textContent = "接收会话";
  get("instruction-label").textContent = operation === "request" ? "任务内容" : "消息内容";
  get("workspace-field").hidden = operation !== "request";
  target.disabled = singleTarget || !peers.size;
  const blocked = prompt ? (!group.enabled || !members.length) : !peers.size;
  graphTopics();
  get("send-task").disabled = state.busy || blocked;
  get("send-task").textContent = {request: "发出请求", message: "发送消息", broadcast: "广播消息", prompt: "加入队列"}[operation];
  get("instruction").maxLength = ["broadcast", "message"].includes(operation) ? 8000 : 10000;
  const tip = get("dispatch-hint");
  tip.hidden = false;
  if (blocked && budget && !boardPanel.peerTasks()) tip.textContent = "当前节点没有可派单的直属下级。本轮平级边只允许信息交换。";
  else if (blocked) tip.textContent = prompt ? "请选择已接入的 Codex 会话。" : "此节点暂无直连邻居。连接节点并保存后即可发送。";
  else if (operation === "broadcast") tip.textContent = "仅发送到 " + peers.size + " 个直连邻居的收件箱。";
  else if (operation === "message") tip.textContent = "关联话题可唤醒正在等待该话题的任务。需要对方开始新工作时请选择协作请求。";
  else if (prompt) tip.textContent = "由所选 Codex 会话使用当前拓扑的 Skill 评估分工。";
  else tip.textContent = "按已保存的连接发起请求。对方可接受、拒绝或询问细节。";
}

function graphMemberLabel(id) {
  const member = currentGroup()?.members.find(node => node.session_id === id);
  return member ? title(memberKey(member)) : id.slice(-8);
}

function renderGraphPosts() {
  const box = get("graph-posts");
  box.replaceChildren();
  if (!state.posts.length) box.append(placeholder("暂无消息"));
  const labels = {queued: "已入队", acknowledged: "已确认", expired: "已过期"};
  for (const post of state.posts) {
    box.append(element("p", graphMemberLabel(post.sender_id) + " → " + graphMemberLabel(post.recipient_id) +
      " · 话题 " + post.topic_id.slice(-8) + " · " + labels[post.status] + " · " + activityFormat.format(post.created_at * 1000)));
  }
}
