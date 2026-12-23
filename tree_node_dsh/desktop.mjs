/** Deliver Tree work inside the DSH desktop host that owns the original session. */
import { randomUUID } from 'node:crypto'
import { readFileSync, readdirSync, mkdirSync, openSync, futimesSync, closeSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { panelServices } from '../agent_harness/panel_services.mjs'
import { encodeSessionRequest, collaborationWake, nativeClaim, nativeSkill, quotaError, quotaReset, taskTools } from '../agent_harness/tree_task_tools.mjs'

export const name = 'tree-desktop-node'
export const inject = ['sessionController', 'sessions', 'tools']

export function requestIdFor(task) {
  return `tree:${task.task_id}:${task.attempt}:${task.stage}`
}

export const buildPrompt = collaborationWake

function localUrl(baseUrl) {
  const url = new URL(baseUrl)
  if (url.protocol !== 'http:' || !['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname) ||
      url.username || url.password || url.pathname !== '/' || url.search || url.hash) {
    throw new Error('Tree 桌面插件需要本机 HTTP 服务地址')
  }
  return url
}

export function createTreePoller({baseUrl, token, sessionId, prompt, fetchImpl = fetch,
                                  serviceId, pollIntervalMs = 2000, logger = console}) {
  const url = localUrl(baseUrl)
  const stopSignal = new AbortController()
  const lease = randomUUID()
  let offered = null
  let turn = null
  let pendingResult = null
  let delivery = null
  let timer
  let polling = false
  let online = false

  async function request(path, body) {
    const response = await fetchImpl(new URL(path, url).href, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', Authorization: `Bearer ${token}`},
      body: encodeSessionRequest(path, body),
      redirect: 'error',
      signal: AbortSignal.timeout(5000),
    })
    if (!response.ok) {
      const error = new Error(`Tree ${path} HTTP ${response.status}`)
      error.status = response.status
      throw error
    }
    return response.json()
  }

  function flushResult() {
    if (delivery) return delivery
    if (!pendingResult) return
    const result = pendingResult
    delivery = request('/sessions/result', result).then(receipt => {
      if ((receipt.status !== 'buffered' || receipt.auto_retry === true) && pendingResult === result) pendingResult = null
      return receipt
    }).catch(error => {
      if ([400, 403, 409].includes(error.status) && pendingResult === result) pendingResult = null
      throw error
    }).finally(() => { delivery = null })
    return delivery
  }

  async function pollOnce() {
    if (stopSignal.signal.aborted || polling) return
    polling = true
    try {
      if (pendingResult) await flushResult()
      const {expected, topology} = await request('/sessions/dsh-desktop/pending', {native_session_id: sessionId})
      await request('/sessions/presence', {lease, active: true})
      online = true
      if (!expected || turn || pendingResult || stopSignal.signal.aborted) return
      const key = (serviceId ? serviceId + ':' : '') + requestIdFor(expected)
      if (offered?.key === key && offered.sent) return
      const generation = offered?.key === key ? offered.generation : 0
      const requestId = generation ? key + ':retry:' + generation : key
      offered = {key, generation, expected, requestId, sent: false, task: null}
      const text = (serviceId ? '【服务 ' + serviceId + '】' : '') + buildPrompt(expected, topology)
      await prompt({sessionId, requestId, mode: 'queue', content: [{type: 'text', text}]},
                   stopSignal.signal)
      if (offered?.requestId === requestId) offered.sent = true
    } finally {
      polling = false
    }
  }

  function observe(session, event) {
    if (session.id !== sessionId) return
    if (event.type === 'user/message' && offered?.requestId && event.data.source?.rpcId === offered.requestId) turn = offered
    if (turn && quotaError(event.data?.error)) turn.quota = quotaReset(event.data.error)
    if (event.type !== 'turn/end' || !turn) return
    if (turn.quota && !turn.expected.task_id.startsWith("mail-") && !turn.expected.task_id.startsWith("board-") && !turn.returned && !pendingResult) {
      pendingResult = {...turn.expected, ...turn.quota, status: 'suspended', content: 'usage_limit_exceeded'}
      turn = null
      offered = null
      return
    }
    if (!turn.task && turn === offered) {
      if (turn.generation < 2) {
        offered = {key: turn.key, generation: turn.generation + 1, sent: false}
      } else {
        logger.warn?.('[tree-desktop-node] 连续三轮未领取，请检查原会话工具', turn.key)
      }
    }
    if (turn.task && !turn.returned && !pendingResult) {
      pendingResult = {...turn.expected, status: 'failed', content: 'DSH 回合已结束，但没有回传有效结果。'}
    }
    turn = null
  }

  async function claim() {
    if (!turn || turn.returned) return {task: null}
    if (turn.task) return nativeClaim(turn.task)
    const current = turn
    const reply = await request('/sessions/claim', {expected: current.expected, include_skill: true})
    if (current.expected.task_id.startsWith("board-")) current.returned = true
    if (current.expected.task_id.startsWith("mail-")) current.returned = true
    current.task = reply.task
    return nativeClaim(current.task)
  }

  async function returnResult({status, content}) {
    if (!turn?.task || turn.returned) throw new Error('当前回合没有已领取的 Tree 委托')
    if (!['completed', 'failed', 'declined', 'needs_clarification'].includes(status) ||
        typeof content !== 'string' || !content.trim() || Array.from(content).length > 16000) {
      throw new Error('Tree 回包状态或正文无效')
    }
    const current = turn
    pendingResult = {...current.expected, status, content}
    current.returned = true
    return flushResult()
  }

  async function requestExtension(args) {
    const current = turn
    if (!current?.task || current.returned) throw new Error('当前回合没有已领取的 Tree 委托')
    const reply = await request('/sessions/extension-request', {...args, ...current.expected})
    current.returned = true
    return reply
  }

  async function taskTool(prepare, args, allowUserTurn) {
    const current = turn
    const upstream = current?.task && !current.returned ? current.expected : undefined
    if (!upstream && !allowUserTurn) throw new Error('当前回合没有已领取的 Tree 委托')
    const [path, body] = prepare(args, upstream)
    if (current && !upstream && ['/delegate', '/delegate-many', '/dispatch-task', '/graph/request', '/board/schedule'].includes(path)) {
      throw new Error('委托回合须先领取任务，结束阶段后不能继续派发')
    }
    if (path === '/task-updates' && !body.task_id) throw new Error('请提供要读取更新的 Tree 任务 ID')
    const reply = await request('/sessions' + path, body)
    if (path === '/load-skill') return nativeSkill(reply)
    if (current && ((path === '/wait-updates' && reply.status === 'waiting_subtask') ||
        (path === '/node-control' && body.action === 'suspend'))) current.returned = true
    return reply
  }

  let failures = 0
  async function run() {
    try {
      await pollOnce()
      failures = 0
    } catch (error) {
      failures++
      if (!stopSignal.signal.aborted && failures === 1) logger.warn?.('[tree-desktop-node]', serviceId, error.message)
    } finally {
      if (!stopSignal.signal.aborted) timer = setTimeout(run, Math.min(30000, pollIntervalMs * 2 ** Math.min(failures, 4)))
    }
  }

  return {
    pollOnce, observe, claim, returnResult, requestExtension, taskTool,
    get inTreeTurn() { return Boolean(turn) },
    start() { timer ??= setTimeout(run, 0) },
    stop() {
      stopSignal.abort()
      clearTimeout(timer)
      if (online) void request('/sessions/presence', {lease, active: false}).catch(() => {})
    },
  }
}

function servicesFor(config) {
  if (!config.services) {
    if (!config.stateDirectory && !config.stateFiles?.length) throw new Error('Tree 桌面插件缺少状态目录')
    return [{...config, baseUrl: config.baseUrl ?? 'http://127.0.0.1:8000'}]
  }
  const ids = new Set(), ports = new Set(), dirs = new Set()
  if (!Array.isArray(config.services) || !config.services.length) throw new Error('缺少服务配置')
  for (const {id, baseUrl, stateDirectory} of config.services) {
    const port = localUrl(baseUrl).port || '80'
    const dir = resolve(stateDirectory).toLowerCase()
    if (typeof id !== 'string' || !/^[a-z][a-z0-9_-]{0,31}$/.test(id) || !stateDirectory ||
        ids.has(id) || ports.has(port) || dirs.has(dir)) throw new Error('Tree 服务名、端口和状态目录必须独立')
    ids.add(id)
    ports.add(port)
    dirs.add(dir)
  }
  return config.services
}

export function apply(ctx, config = {}) {
  const configured = servicesFor(config)
  let services = configured
  const pollers = new Map()
  // Keep ownership pinned through turn/end even when a state file is replaced mid-turn.
  const owners = new Map()
  const matching = id => [...pollers.values()].filter(x => x.sessionId === id)
  function discover() {
    if (config.services) services = panelServices(configured, 'dsh')
    const candidates = new Map(), credentials = new Set(), duplicates = new Set()
    for (const service of services) {
      const files = config.services ? [] : [...(service.stateFiles || [])]
      if (service.stateDirectory) {
        try {
          for (const name of readdirSync(service.stateDirectory)) {
            if (/^desktop-[a-f0-9]+\.json$/.test(name)) files.push(join(service.stateDirectory, name))
          }
        } catch (error) {
          if (error.code !== 'ENOENT') console.warn('[tree-desktop-node] 目录不可用', service.id)
        }
      }
      for (const path of new Set(files)) {
        try {
          const {tree, dsh} = JSON.parse(readFileSync(path, 'utf8'))
          if (!tree?.token || !dsh?.session_id || dsh.require_existing_session !== true ||
              dsh.desktop_native !== true) continue
          // Never follow a URL supplied by a credential file.
          if (service.id?.startsWith('release') && !tree.runtime_file && !tree.base_url) continue
          if (config.services && tree.base_url && localUrl(tree.base_url).origin !== localUrl(service.baseUrl).origin) continue
          if (config.services && tree.runtime_file) {
            const runtimePath = resolve(service.stateDirectory, '../../runtime.json')
            if (resolve(tree.runtime_file) !== runtimePath) continue
            const runtime = JSON.parse(readFileSync(runtimePath, 'utf8'))
            if (runtime.service !== 'agentlink' || !service.id?.startsWith('release') ||
                String(runtime.port) !== localUrl(service.baseUrl).port) continue
          }
          const key = JSON.stringify([service.id, dsh.session_id])
          if (credentials.has(tree.token)) duplicates.add(tree.token)
          credentials.add(tree.token)
          candidates.set(key, {service, token: tree.token, sessionId: dsh.session_id})
        } catch {
          console.warn('[tree-desktop-node] 跳过无效状态文件', service.id)
        }
      }
    }
    for (const [key, old] of pollers) {
      if (candidates.get(key)?.token === old.token && !duplicates.has(old.token)) continue
      old.poller.stop()
      pollers.delete(key)
    }
    for (const [key, entry] of candidates) {
      const {service, token, sessionId} = entry
      if (pollers.has(key) || duplicates.has(token)) continue
      const poller = createTreePoller({
        baseUrl: service.baseUrl, serviceId: service.id, token, sessionId,
        pollIntervalMs: config.pollIntervalMs,
        prompt: (request, signal) => ctx.sessionController.prompt(request, signal),
      })
      pollers.set(key, {...entry, poller})
      poller.start()
    }
  }
  const toolOutput = {schema: {type: 'string'}, render: (_args, text) => [{type: 'text', text}]}
  const when = ({agent}) => matching(agent?.id).some(x => x.poller.inTreeTurn)
  const register = (name, description, properties, execute, required = Object.keys(properties),
    available = when) => {
    if (available !== when && config.services) {
      properties = {...properties, tree_service: {type: 'string',
        description: '手动操作多服务会话时必须指定来源。自动委托固定使用唤醒服务。'}}
    }
    ctx.tools.register({
      name, description, output: toolOutput,
      parameters: {type: 'object', properties, required, additionalProperties: false},
      async execute({tree_service, ...args}, context) {
        if (!available(context)) throw new Error('当前回合未获授权调用该 Tree 工具')
        const entries = matching(context.agent.id)
        const owner = owners.get(context.agent.id)
        const active = entries.filter(x => x.poller.inTreeTurn)
        if (owner && (active.length !== 1 || active[0] !== owner)) throw new Error('当前委托的服务已断开')
        const choices = active.length ? active : entries.filter(x => !tree_service || x.service.id === tree_service)
        if (choices.length !== 1 || (tree_service && choices[0].service.id !== tree_service)) {
          throw new Error(active.length ? '不能跨服务操作当前委托' : '请明确指定 tree_service，已接入：' + entries.map(x => x.service.id).join(', '))
        }
        return JSON.stringify(await execute(choices[0].poller, args))
      },
    }, {when: available})
  }
  register('tree_claim_task', '收到唤醒消息时领取当前阶段及共享 Skill，先读 task.skill.body。', {}, poller => poller.claim())
  register('tree_return_task', '向任务发起者回传产物、失败原因或澄清问题。', {
    status: {type: 'string', enum: ['completed', 'failed', 'declined', 'needs_clarification']},
    content: {type: 'string'},
  }, (poller, args) => poller.returnResult(args))
  register('tree_request_time_extension', '硬截止前，请任务发起者审批下一阶段所需时间。成功提交后结束当前回合。', {
    requested_seconds: {type: 'integer', minimum: 1},
    reason: {type: 'string', maxLength: 2000},
    progress: {type: 'string', maxLength: 8000},
  }, (poller, args) => poller.requestExtension(args))
  for (const [name, description, schema, prepare, allowUserTurn] of taskTools) {
    register(name, description, schema.properties, (poller, args) => poller.taskTool(prepare, args, allowUserTurn),
      schema.required, allowUserTurn ? ({agent}) => matching(agent?.id).length > 0 : when)
  }
  ctx.on('session/event', (session, event) => {
    for (const entry of matching(session.id)) {
      entry.poller.observe(session, event)
      if (entry.poller.inTreeTurn) owners.set(session.id, entry)
    }
    if (event.type === 'turn/end') owners.delete(session.id)
  })
  // AgentLink checks the plugin liveness marker separately from authenticated node leases.
  function pulse() {
    for (const service of services) {
      if (!service.stateDirectory || !service.id?.startsWith('release')) continue
      try {
        mkdirSync(service.stateDirectory, {recursive: true})
        const fd = openSync(join(service.stateDirectory, '.adapter-active'), 'a')
        try {
          const now = new Date()
          futimesSync(fd, now, now)
        } finally { closeSync(fd) }
      } catch { /* An unavailable marker must not block another service. */ }
    }
  }
  ctx.effect(() => {
    pulse()
    const heartbeat = setInterval(pulse, 5000)
    discover()
    const timer = setInterval(discover, 2000)
    return () => {
      clearInterval(timer)
      clearInterval(heartbeat)
      for (const {poller} of pollers.values()) poller.stop()
      pollers.clear()
      owners.clear()
    }
  })
}
