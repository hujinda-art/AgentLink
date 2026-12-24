/** Tool definitions shared by the OpenCode and DeepSeek session adapters. */
import { readFileSync, mkdirSync, openSync, closeSync, futimesSync } from 'node:fs'
import { join, resolve, basename } from 'node:path'

export function stateDirectories(directory) {
  if (!directory) return []
  const dirs = [directory]
  try {
    const registry = JSON.parse(readFileSync(resolve(directory, '../release-instances.json'), 'utf8'))
    for (const [name, port] of Object.entries(registry)) {
      if (/^release[a-z0-9_-]{1,24}$/.test(name) && Number.isInteger(port) && port >= 1024 && port <= 65535)
        dirs.push(resolve(directory, '../instances', name, 'data', basename(directory)))
    }
  } catch { /* Standalone service without additional instances. */ }
  return dirs
}

// This liveness signal carries no thread IDs or credentials. Never block delivery on it.
export function adapterPulse(directory) {
  if (!directory) return () => {}
  const pulse = directory => {
    try {
      mkdirSync(directory, {recursive: true})
      const fd = openSync(join(directory, '.adapter-active'), 'a')
      try { const now = new Date(); futimesSync(fd, now, now) } finally { closeSync(fd) }
    } catch {}
  }
  const tick = () => stateDirectories(directory).forEach(pulse)
  tick()
  const timer = setInterval(tick, 5000)
  timer.unref?.()
  return () => clearInterval(timer)
}

// Managed desktop sessions follow the active profile, including a port change on restart.
export function hostOrigin(runtimeFile, fallback) {
  if (!runtimeFile) return fallback
  const state = JSON.parse(readFileSync(runtimeFile, 'utf8'))
  if (state.service !== 'agentlink' || !Number.isInteger(state.port) || state.port < 1 || state.port > 65535) {
    throw new Error('AgentLink 服务记录无效')
  }
  return 'http://127.0.0.1:' + state.port
}

const cursor = { type: 'integer', minimum: 0 }
const text = { type: 'string' }
const id = { type: 'string', minLength: 1, maxLength: 64 }
const object = (properties, required = Object.keys(properties)) => ({
  type: 'object', properties, required, additionalProperties: false,
})
const positive = { type: 'integer', minimum: 1 }
const files = {type: 'array', maxItems: 64, items: {type: 'string', maxLength: 512},
  description: '相对于执行者工作目录的文件路径。省略两份清单时按整个目录调度。'}
const access = { type: 'string', enum: ['read', 'write'], description: '纯只读可并行用 read，默认独占 write。收到 workspace_notice 时按提示让出工作区。' }

export function encodeSessionRequest(path, body) {
  const json = JSON.stringify(body)
  const bytes = Buffer.byteLength(json, 'utf8')
  const limit = ['/sessions/delegate-many', '/sessions/graph/request', '/sessions/dispatch-task'].includes(path) ? 1048576 : 65536
  if (bytes > limit) throw new Error(`请求为 ${bytes} 字节，超过 ${limit} 字节上限，未发送。请精简内容。`)
  return json
}
const graphRoute = { graph_id: id, revision: positive, request_id: id }
const graphText = { ...graphRoute, text: { ...text, minLength: 1, maxLength: 8000 }, topic_id: id }

// Keep native invocation details here. Collaboration policy comes from the host's SKILL.md.
export function collaborationWake(expected, topology = 'tree') {
  if (expected.task_id.startsWith('mail-')) return '【会话消息提醒】' + expected.task_id +
    '。先用 tree_claim_task 领取，空则结束。按 notifications 和 task.skill.native_tools 读取并确认收件箱或任务更新。仅在需要时答复，不回复回执。没有新委托，禁止 tree_return_task。'
  const graph = topology === 'graph'
  return [
    `【${topology === 'hybrid' ? 'Hybrid 协作请求' : graph ? 'Graph 协作请求' : 'Tree 委托'}】task_id=${expected.task_id} attempt=${expected.attempt} stage=${expected.stage}`,
    '先调用 tree_claim_task。task 为空时结束本轮。读取 task.skill.body，按 task.skill.native_tools 对照当前客户端工具，再执行 task.instruction。graph_mail_pending=true 时先用 graph_messages 读信并按 next_after 确认。',
    '若没有返回共享 Skill，请停止并报告宿主版本或加载问题。回传使用 tree_return_task，成功后在原窗口简述结果。',
  ].join('\n')
}

const dispatch_policy = {type:'string',enum:['atomic','best_effort','wait_available']}
const delivery_policy = {type:'string',enum:['private','inherit_on_takeover','share_upstream']}
const sharedNames = {
  get_collaboration_context:'tree_collaboration_context', dispatch_task:'tree_dispatch_task',
  claim_task: 'tree_claim_task', return_task: 'tree_return_task', request_time_extension: 'tree_request_time_extension',
  request_recovery_probe: 'tree_request_recovery_probe',
  control_node: 'tree_control_node', control_task: 'tree_control_task',
  get_task_status: 'graph_task_status', get_batch_status: 'graph_batch_status',
  provide_clarification: 'graph_clarify', decide_time_extension: 'graph_decide_extension',
  send_task_message: 'tree_send_message', read_task_updates: 'tree_read_updates', wait_task_updates: 'tree_wait_updates',
}

export function nativeSkill(skill) {
  if (!skill?.body || !['tree-session-collaboration', 'graph-session-collaboration', 'hybrid-session-collaboration'].includes(skill.name)) {
    throw new Error('未收到共享协作 Skill，请检查宿主版本和 SKILL.md')
  }
  const graph = skill.name !== 'tree-session-collaboration'
  const names = graph ? {
    get_graph: 'graph_get', request_collaboration: 'graph_request', configure_graph: 'graph_configure',
    send_peer_message: 'graph_send', broadcast_message: 'graph_broadcast', read_graph_messages: 'graph_messages',
  } : {get_tree: 'tree_list_children', delegate: 'tree_delegate_many', delegate_many: 'tree_delegate_many',
    configure_tree: 'tree_configure', move_tree_node: 'tree_move_node'}
  return {
    ...skill,
    native_tools: {...sharedNames, ...names},
    invocation: '本端按实际工具参数调用。插件自动关联领取阶段和 upstream，不重复领取。' +
      (graph ? '' : '根或中间节点可从用户回合独立委派，单项也传 tasks 数组。单项查任务，多项查批次。仅 can_manage_tree 为真且用户明确要求时改树。'),
  }
}

export function nativeClaim(task) {
  return {task: task ? {...task, skill: nativeSkill(task.skill)} : null}
}

// Forward only reset metadata, never raw provider errors or response headers.
export function quotaReset(error, now = Date.now() / 1000) {
  for (const data of [error, error?.data, error?.metadata]) {
    if (!data) continue
    const value = data.resetsAt ?? data.resetAt ?? data.reset_at ?? data.resets_at
    const epoch = Number(value)
    const reset = Number.isFinite(epoch) ? (epoch >= 1e12 ? epoch / 1000 : epoch)
      : typeof value === 'string' ? Date.parse(value) / 1000 : NaN
    if (reset > now) return {reset_at: Math.ceil(reset)}
    const retry = Number(data.retryAfterSeconds ?? data.retry_after ?? data.responseHeaders?.['retry-after'])
    if (Number.isFinite(retry) && retry > 0) return {reset_at: Math.ceil(now + retry)}
  }
  return {}
}

export function quotaError(error) {
  const code = error?.code ?? error?.name ?? error?.type
  return ['usageLimitExceeded', 'insufficient_quota', 'quota_exceeded', 'usage_limit_exceeded'].includes(code)
    || /usage limit (?:reached|exceeded)|hit your usage limit|(?:使用|用量)额度已(?:用完|耗尽)/i.test(error?.message ?? '')
}

export const taskTools = [
  ['tree_collaboration_context','查看本节点职责、直连方向、任务和权限。',object({}),()=>['/collaboration-context',{}],true],
  ['tree_dispatch_task','统一派发。传上下文的 revision、graph_id 与 target_id，默认只读。',object({
    revision:cursor,graph_id:id,request_id:id,dispatch_policy,
    tasks:{type:'array',minItems:1,maxItems:31,items:object({target_id:id,binding_id:id,instruction:text,
      context:text,workspace_access:{...access,description:'默认 read，只读。写入须有 write 权限。'},delivery_policy,read_files:files,write_files:files,
      stage_timeout_seconds:positive,task_timeout_seconds:positive},['target_id','instruction'])}
  },['revision','request_id','tasks']), (args,upstream)=>['/dispatch-task',{...args,upstream}],true],
  ['tree_load_skill', '用户要求在已有会话中进行 Tree、Graph 或 Hybrid 协作、查进度、处理超时或接管时，先读取当前协作组的共享 Skill。自动领取已提供正文，普通问答无需加载。',
    object({}), () => ['/load-skill', {}], true],
  ['tree_request_recovery_probe', '请求探测直属下级或 Hybrid 管理员同组节点的额度，检查 presence.quota_probe。不可强制恢复。',
    object({session_id: id}), args => ['/quota-probe', args], true],
  ['tree_control_node', '本节点额度耗尽时 suspend 并说明 reason，停止工作。恢复可用后 resume 再领取。',
    object({action: {type: 'string', enum: ['suspend','resume']}, reason: text}, ['action']),
    args => ['/node-control', args], true],
  ['tree_control_task', '发起人暂停或恢复直属任务。软超时可用 extend 传最新 alert_seq 和 seconds 续时。确认执行者停止后 takeover 接管，inspect 查看下游，can_finish 后 finish 提交 output。',
    object({task_id: id, action: {type: 'string', enum: ['suspend','resume','takeover','inspect','finish','extend']},
      reason: text, output: text, seconds: positive, alert_seq: positive}, ['task_id','action']), args => ['/task-control', args], true],
  ['graph_get', '查看 Graph 或 Hybrid 邻居能力、负载、图版本、未读消息及 query_context。先查近期查询与成本提示，再决定是否派发。',
    object({}), () => ['/graph/describe', {}], true],
  ['graph_request', '向 Graph 或 Hybrid 的 peers 中的平级节点或下级发起异步协作。先用 graph_get 确认目标，重试沿用原 request_id。', object({
    ...graphRoute, dispatch_policy,
    tasks: { type: 'array', minItems: 1, maxItems: 31, items: object({
      peer_id: id, binding_id: id, instruction: text, context: text, workspace_access: access, delivery_policy,
      read_files: files, write_files: files,
      stage_timeout_seconds: positive, task_timeout_seconds: positive,
    }, ['peer_id', 'instruction']) },
  }), (args, upstream) => ['/graph/request', { ...args, upstream }], true],
  ['graph_send', '给直连邻居发 Graph 消息，关联话题可传 topic_id。需要启动回合交付成果时用 graph_request。',
    object({ ...graphText, peer_id: id }, [...Object.keys(graphRoute), 'text', 'peer_id']),
    args => ['/graph/send', { ...args, broadcast: false }], true],
  ['graph_broadcast', '把同一条消息发到所有直连邻居的收件箱。',
    object(graphText, [...Object.keys(graphRoute), 'text']),
    args => ['/graph/send', { ...args, broadcast: true }], true],
  ['graph_messages', '读取 Graph 消息，首次 after 为 0，处理后用 next_after 再次读取并确认。',
    object({ after: cursor }), args => ['/graph/messages', args], true],
  ['graph_configure', '用户明确要求且 graph_get 显示 can_manage_graph 时调整图，Hybrid 用 custom，完整传入 links 层级边及 edges 平级边。',
    object({ graph_id: id, revision: positive, template: { type: 'string', enum: ['mesh', 'ring', 'custom'] },
      links: {type: 'array', items: object({parent_id: id, child_id: id})},
      edges: { type: 'array', items: object({ source_id: id, target_id: id }) } }, ['graph_id', 'revision', 'template']),
    args => ['/graph', args], true],
  ['graph_task_status', '查询本人参与的任务。发起人处理后用 acknowledge=true 确认回包。',
    object({ task_id: id, acknowledge: { type: 'boolean' } }, ['task_id']),
    args => ['/task-status', args], true],
  ['graph_batch_status', '查询本人发起的批次，处理后用 acknowledge=true 释放回包容量。',
    object({ batch_id: id, acknowledge: { type: 'boolean' } }, ['batch_id']),
    args => ['/batch-status', args], true],
  ['graph_clarify', '向等待澄清的请求补充信息，event_seq 取当前 result_seq。',
    object({ task_id: id, event_seq: positive, context: text }),
    (args, upstream) => ['/clarify', { ...args, upstream }], true],
  ['graph_decide_extension', '审批请求的加时申请，approved_seconds 为 0 时拒绝。',
    object({ task_id: id, event_seq: positive, approved_seconds: cursor, total_extension_seconds: cursor }),
    (args, upstream) => ['/extension-decision', { ...args, upstream }], true],
  ['tree_list_children', '查看自身身份、改树权限、直属下级能力、负载、绑定 ID 和拓扑版本。先查 query_context 的近期查询与成本提示。', object({}),
    () => ['/task-children', {}], true],
  ['tree_configure', '仅根节点按用户明确指令改树。先确认 can_manage_tree 和 revision。chain 传根起始的 order，custom 传全部 links。',
    object({revision: cursor, template: {type: 'string', enum: ['star', 'chain', 'custom']},
      order: {type: 'array', items: id}, links: {type: 'array', items: object({parent_id: id, child_id: id})}},
    ['revision', 'template']), args => ['/tree', args], true],
  ['tree_move_node', '仅根节点按用户要求移动节点。省略 parent_id 时解除该节点的上级绑定。',
    object({revision: cursor, child_id: id, parent_id: id}, ['revision', 'child_id']),
    args => ['/tree/move', args], true],
  ['tree_delegate_many', '用户要求协作时根和中间节点可直接委派直属下级。领取后的委派自动关联本阶段。用树版本、绑定 ID 和稳定的 request_id。', object({
    topology_revision: cursor, request_id: id, dispatch_policy,
    tasks: { type: 'array', minItems: 1, items: object({
      child_id: id, binding_id: id, instruction: text, context: text, workspace_access: access, delivery_policy,
      read_files: files, write_files: files,
      stage_timeout_seconds: { type: 'integer', minimum: 1 }, task_timeout_seconds: { type: 'integer', minimum: 1 },
    }, ['child_id', 'binding_id', 'instruction']) },
  }), ({ tasks, ...fields }, upstream) => [tasks.length === 1 && !fields.dispatch_policy ? '/delegate' : '/delegate-many', {
    ...fields, ...(tasks.length === 1 && !fields.dispatch_policy ? tasks[0] : { tasks }), upstream, background: Boolean(upstream),
  }], true],
  ['tree_send_message', '向指定任务的另一方发送消息，重试请沿用 request_id。', object({
    task_id: id, kind: { type: 'string', enum: ['note', 'question', 'answer', 'progress'] },
    text: { type: 'string', minLength: 1, maxLength: 8000 },
    request_id: id,
  }, ['task_id', 'kind', 'text']), args => ['/task-message', args], true],
  ['tree_read_updates', '立即读取任务消息、Graph 同话题消息和分工回包。处理后用 next_after 继续读。',
    object({ after: cursor, task_id: id }, ['after']),
    ({ after, task_id }, upstream) => ['/task-updates', { task_id: task_id ?? upstream?.task_id, after }], true],
  ['tree_wait_updates', '无独立工作可做时等下一条消息。有未读更新就立即返回，否则结束当前阶段并在收到更新后续跑。',
    object({ after: cursor, progress: { type: 'string', maxLength: 8000 } }, ['after']),
    (args, upstream) => ['/wait-updates', { upstream, ...args }]],
]
