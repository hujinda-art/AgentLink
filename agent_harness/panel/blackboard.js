"use strict";
fetch("/health", {cache:"no-store"}).then(r=>r.json()).then(info=>{
  if (!info.tree_service) return;
  const label = info.tree_service+" · "+location.port;
  document.title = label+" | "+document.title;
  document.querySelector("header h1").textContent = "协作黑板 · "+label;
}).catch(()=>{});
const el = id => document.getElementById(id);
const access = {wake:"允许唤醒",mute:"关闭唤醒",join_council:"加入决策区",write:"可写委派",read:"只读委派",exchange:"仅交流",add_peer:"新增平级连接",add_child:"新增直属下级",remove:"解除连接"};
const auditLabels = {"council.removed":"移出决策区",opened:"开启 Strict", requested:"申请讨论区", approved:"批准讨论区", denied:"拒绝讨论区",
  revoked:"撤销讨论区", withdrawn:"撤回公告", "proposal.approved":"发布公告", "proposal.denied":"拒绝公告",
  "room.revoked":"撤销讨论区", "create-region":"创建区域", "close-region":"关闭区域",
  "verify-roles":"核验业务角色", "options":"调整黑板功能", "publication.created":"发布公开稿", "issue.assigned":"区域问题已派发", "topology.changed":"拓扑更新", "policy.reconciled":"调整受影响授权",
  "change.requested":"提交变更申请", "change.approved":"批准变更", "change.denied":"拒绝变更"};
let secret = "", group, generation = 0, signature = "", loading = false;
function node(tag, text = "", style = "") {
  const item = document.createElement(tag);
  item.textContent = text;
  item.className = style;
  return item;
}
function status(text, error = false) {
  el("status").textContent = text;
  el("status").className = error ? "error" : "";
}
function setLoading(value) {
  loading = value;
  el("groups").disabled = el("key").disabled = value;
}
function lock() {
  generation++;
  secret = signature = "";
  el("key").value = "";
  el("lock").hidden = el("content").hidden = true;
  el("auth").hidden = !group?.strict;
  for (const id of ["metrics","levels","matrix","route","queue","rooms","public","audit"]) el(id).replaceChildren();
  status(!group ? "请先在协作面板保存协作组。" : group.strict ? "已锁定" : "当前组未开启 Strict，请在协作面板中开启。");
}
async function call(operation, fields = {}) {
  const response = await fetch("/tree-panel/api/board", {method:"POST",redirect:"error",cache:"no-store",
    headers:{"Content-Type":"application/json","X-Board-Key":secret},
    body:JSON.stringify({root_id:group.root_id,revision:group.revision,operation,...fields})});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "黑板请求失败");
  return data;
}
function render(data) {
  const members = data.tree.members;
  const names = new Map(members.map(m => [m.session_id, m.label + " · " + m.session_id.slice(-5)]));
  const name = id => names.get(id) || (id === "operator" ? "面板用户" : "已移出成员");
  const date = value => new Date(value * 1000).toLocaleString("zh-CN");
  const pending = data.rooms.filter(r => r.state === "pending");
  const rooms = data.rooms.filter(r => r.state === "approved");
  function card(id, head, detail) {
    const row = node("article");
    row.append(node("strong",head),node("p",detail));
    el(id).append(row);
    return row;
  }
  for (const id of ["metrics","levels","matrix","route","queue","rooms","public","audit"]) el(id).replaceChildren();
  for (const [label,value] of [["拓扑版本",data.tree.topology.toUpperCase()+" · "+data.topology_revision],
    ["权限版本","V"+data.policy_revision],["讨论中",rooms.length],["待审核",pending.length+data.changes.length]]) {
    const box = node("div");
    box.append(node("small",label),node("strong",String(value)));
    el("metrics").append(box);
  }
  const routes = new Map(data.routes.map(r=>[r.source+"/"+r.target,r.access]));
  const table = node("table"), head = table.createTHead().insertRow();
  head.append(node("th","发起 ↓ / 接收 →"));
  for (const m of members) head.append(node("th",name(m.session_id)));
  const body = table.createTBody();
  for (const {session_id:a} of members) {
    const row = body.insertRow();
    row.append(node("th",name(a)));
    for (const {session_id:b} of members) {
      const cell = row.insertCell();
      const grant = routes.get(a+"/"+b) || (routes.has(b+"/"+a) ? "exchange" : null);
      if (!grant) {cell.textContent = a === b ? "·" : "—";continue;}
      const btn = node("button",access[grant],grant);
      btn.title = name(a)+" → "+name(b)+" · "+access[grant];
      btn.onclick = () => {
        const detail = el("route");
        detail.replaceChildren(node("strong",btn.title));
        const muted = data.muted.some(([from,to])=>from===a && to===b);
        controls(detail,"wake",{source:a,target:b,policy_revision:data.policy_revision,enabled:muted},
          [[muted?"wake":"mute",muted?"允许唤醒":"关闭唤醒"]]);
        if (!routes.has(a+"/"+b) || (!data.peer_tasks && routes.has(b+"/"+a))) return;
        const picker = node("select");
        picker.setAttribute("aria-label","方向权限");
        for (const choice of ["exchange","read","write"]) picker.append(new Option(access[choice],choice));
        picker.value = grant;
        const save = node("button","保存权限","approve");
        save.onclick = async () => {
          if (loading || picker.value === grant || !confirm("确认调整该方向？不符合新权限的未启动任务将取消，执行中任务继续。")) return;
          const stamp = generation;
          setLoading(true);
          try {
            await call("access",{run_id:data.run_id,policy_revision:data.policy_revision,
              source:a,target:b,access:picker.value});
          } catch(error) {
            if (stamp === generation) status(error.message,true);
            return;
          } finally {setLoading(false);}
          if (stamp === generation) await refresh();
        };
        detail.append(node("br"),picker,save);
      };
      cell.append(btn);
    }
  }
  el("matrix").append(table);
  card("levels","架构管理员",data.admin ? name(data.admin) : "仅面板用户审批");
  card("levels","L0 / L1 · 私有记录与任务","仅作者或任务双方可见，管理视图隐藏正文。");
  card("levels","L2 · 信息交换","直连会话双向交流，临时讨论区独立授权。");
  const council = card("levels","L3 · 决策成员",data.council.map(name).join("、") || "未开放");
  for (const target of data.council) {
    if (target !== data.council_root) controls(council,"remove-council",
      {target,policy_revision:data.policy_revision},[["remove","移出 "+name(target)]]);
  }
  card("levels","L4 · 组内公共区","计数"+(data.allow_status?"开启":"关闭")+" · 公告"+(data.allow_public?"开启":"关闭"));
  function controls(row, operation, fields, actions) {
    for (const [action,label] of actions) {
      const btn = node("button",label,action);
      btn.onclick = async () => {
        if (loading || !confirm("确认"+label+"？"+row.querySelector("strong").textContent)) return;
        const stamp = generation;
        setLoading(true);
        try {
          await call(operation,{run_id:data.run_id,action,...fields});
          if (stamp === generation) signature = "";
        } catch(error) {
          if (stamp === generation) status(error.message,true);
          return;
        } finally {setLoading(false);}
        if (stamp === generation) await refresh();
      };
      row.append(btn);
    }
  }
  const opts=data.options || {moderation:false,help:false,routing:false};
  for (const [key,title,hint] of [
    ["moderation","管理员审核公告","开启时同时允许组内公告。仅新提案可交给独立管理员，关闭后已有公告仍保留。"],
    ["help","匿名提问与求助","全组可见。审批入区后双方身份可见。关闭时撤回求助及关联讨论。"],
    ["routing","区域问题调度","授权作者明确发起时，按标签和负载选择有权执行的只读节点。"]
  ]) {
    const row=card("levels",title+" · "+(opts[key]?"开启":"关闭"),hint);
    controls(row,"options",{...opts,[key]:!opts[key],policy_revision:data.policy_revision,
      enable_public:key==="moderation" && !opts[key]},[["toggle",opts[key]?"关闭":"开启"]]);
  }
  const privacyNames=["普通","限制公开","高保密 · 禁止跨区复用"];
  if (opts.help) {
    const roles=card("levels","核验业务角色","需要限定应答身份时，由面板用户核验。多个角色用逗号分隔，留空保存可清除。");
    const who=node("select"), value=node("input"), verify=node("button","保存核验角色");
    who.setAttribute("aria-label","选择成员");
    value.setAttribute("aria-label","业务角色");
    for (const [id,label] of names) {
      const choice=node("option",label);
      choice.value=id;
      who.append(choice);
    }
    who.onchange=()=>{value.value=(data.verified_roles?.[who.value] || []).join("，")};
    who.onchange();
    verify.onclick=async()=>{
      if (loading) return;
      const stamp=generation;
      setLoading(true);
      try {
        await call("verify-roles",{run_id:data.run_id,policy_revision:data.policy_revision,
          target:who.value, roles:value.value.split(/[,，]/).map(x=>x.trim()).filter(Boolean)});
        if(stamp===generation) signature="";
      } catch(error) {if(stamp===generation)status(error.message,true);return}
      finally {setLoading(false)}
      if(stamp===generation)await refresh();
    };
    roles.append(who,value,verify);
  }
  for (const area of data.regions || []) {
    const row=card("levels","L3 · "+area.name+" · "+privacyNames[area.privacy || 0],area.members.map(name).join("、")+"\n决策成员 "+
      (area.deciders.map(name).join("、") || "无"));
    controls(row,"close-region",{region_id:area.region_id,policy_revision:data.policy_revision},[["close","关闭区域并撤权"]]);
  }
  const form=card("levels","新建 L3 长期区域","本轮内跨任务有效，决策者须同时选为成员。");
  const areaName=node("input");
  areaName.placeholder="区域名称";
  areaName.maxLength=60;
  const sensitivity=node("select");
  sensitivity.setAttribute("aria-label","区域保密等级");
  privacyNames.forEach((label,i)=>{
    const choice=node("option",label);
    choice.value=String(i);
    sensitivity.append(choice);
  });
  form.append(areaName,sensitivity);
  const boxes=members.map(m=>{
    const line=node("div","","region-choice");
    const user=node("input"),decider=node("input");
    user.type=decider.type="checkbox";
    const label=node("label"),role=node("label");
    label.append(user,name(m.session_id));role.append(decider,"决策");
    line.append(label,role);form.append(line);
    decider.onchange=()=>{if(decider.checked)user.checked=true};
    user.onchange=()=>{if(!user.checked)decider.checked=false};
    return {id:m.session_id,user,decider};
  });
  const save=node("button","创建区域");
  save.onclick=async()=>{
    if(loading) return;
    const stamp=generation;
    setLoading(true);
    try {
      await call("create-region",{run_id:data.run_id,policy_revision:data.policy_revision,
        name:areaName.value.trim(),privacy:Number(sensitivity.value),members:boxes.filter(x=>x.user.checked).map(x=>x.id),
        deciders:boxes.filter(x=>x.decider.checked).map(x=>x.id)});
      if(stamp===generation) signature="";
    } catch(error) {if(stamp===generation)status(error.message,true);return}
    finally {setLoading(false)}
    if(stamp===generation)await refresh();
  };
  form.append(save);
  for(const post of data.help_posts || []) {
    const state={searching:"匹配中",unmatched:"自动匹配结束",answered:"已匿名答复",matched:"已进入讨论区"};
    card("public",(state[post.matching] || "待应答")+" · "+post.title,
      post.body+(post.answer?"\n匿名答复 · "+post.answer:"")+
      (post.required_role?"\n需核验 · "+post.required_role:"")+"\n"+post.tags.join(" · ")+" · "+date(post.expires_at)+" 到期");
  }
  const choices = [["approve","批准"],["deny","拒绝"]];
  for (const change of data.changes) {
    const row = card("queue",name(change.requester)+" → "+name(change.target)+" · "+access[change.kind],
      change.purpose+" · 截止 "+date(change.expires_at));
    controls(row,"change",{change_id:change.change_id},choices);
  }
  for (const r of data.rooms) {
    const active = r.state === "approved";
    const row = card(active?"rooms":"queue",r.purpose, r.members.map(name).join("、")+"\n"+
      name(r.requester)+" 发起 · "+privacyNames[r.privacy || 0]+" · 授权 "+r.ttl_seconds+" 秒 · 截止 "+date(r.expires_at));
    controls(row,"room",{room_id:r.room_id},active?[["revoke","撤销讨论区"]]:choices);
  }
  if (!el("queue").childElementCount) el("queue").append(node("p","暂无连接、权限或讨论申请。公告提案在协作面板审核。"));
  if (!rooms.length) el("rooms").append(node("p","暂无有效的临时讨论区。"));
  const counts = data.task_counts;
  if (counts) card("public","本轮任务","运行 "+(counts.running||0)+" · 等待 "+(counts.waiting||0)+" · 完成 "+(counts.completed||0)+" · 其他 "+(counts.other||0));
  for (const post of data.public) {
    if (post.expert_id) card("public","能力名片 · "+post.title,name(post.expert_id)+" · "+post.expert_id+"\n"+post.body);
    else card("public",post.title,post.body);
  }
  if (!data.public.length) el("public").append(node("p",data.allow_public?"暂无公告":"公告未开放"));
  for (const log of data.audit) card("audit",auditLabels[log.action] || access[log.action.replace("policy.","")] || log.action,
    date(log.created)+" · "+(log.actor?name(log.actor):"用户或宿主")+
    (log.kind ? "\n"+name(log.requester)+" → "+name(log.target)+" · "+access[log.kind] : ""));
}
async function refresh() {
  if (loading) return;
  const stamp = generation;
  setLoading(true);
  try {
    const response = await fetch("/tree-panel/api/groups",{cache:"no-store"});
    const {groups} = await response.json();
    if (stamp !== generation) return;
    const picker = el("groups");
    const root = picker.value || new URLSearchParams(location.search).get("root");
    picker.replaceChildren(...groups.map(g => new Option(g.members[0].label+" · "+g.topology+" · "+g.root_id.slice(-6),g.root_id)));
    const current = groups.find(g => g.root_id === root) || groups[0];
    if (current) picker.value = current.root_id;
    const changed = group?.root_id !== current?.root_id || group?.strict !== current?.strict;
    group = current;
    if (changed || !group || !secret) {lock();return;}
    const data = await call("dashboard");
    if (stamp !== generation) return;
    if (data.mode !== "strict") {lock();return;}
    const next = JSON.stringify(data);
    if (signature !== next) render(data);
    signature = next;
    el("content").hidden = el("lock").hidden = false;
    el("auth").hidden = true;
    status("工作空间 "+data.workspace_id.slice(-8)+" · 已更新 "+new Date().toLocaleTimeString("zh-CN"));
  } catch(error) {
    if (stamp === generation) {lock();status(error.message,true);}
  } finally {setLoading(false);}
}
el("key").onchange = async event => {
  const file = event.target.files[0], stamp = generation;
  if (!file) return;
  try {
    if (file.size > 1024) throw new Error();
    const value = (await file.text()).trim();
    if (stamp !== generation) return;
    if (!/^[A-Za-z0-9_-]{32,}$/.test(value)) throw new Error();
    secret = value;
    el("key").value = "";
    await refresh();
  } catch {lock();status("请重新选择本机管理密钥。",true);}
};
el("refresh").onclick = refresh;
el("lock").onclick = lock;
el("groups").onchange = () => {lock();group = null;void refresh();};
window.addEventListener("pagehide",lock);
setInterval(()=>{if (secret && !document.hidden) void refresh();},5000);
void refresh();
