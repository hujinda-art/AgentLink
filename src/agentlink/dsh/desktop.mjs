/** Deliver Tree work inside the DSH desktop host that owns the original session. */
import { stateDirectories } from '../host/tree_task_tools.mjs'
import { randomUUID } from 'node:crypto'
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { adapterPulse, hostOrigin, encodeSessionRequest, collaborationWake, nativeClaim, nativeSkill, quotaError, quotaReset, taskTools } from '../host/tree_task_tools.mjs'

export const name = 'tree-desktop-node'
export const inject = ['sessionController', 'sessions', 'tools']

export function requestIdFor(task) {
  return `tree:${task.task_id}:${task.attempt}:${task.stage}`
}

export const buildPrompt = collaborationWake

export function createTreePoller({baseUrl, runtimeFile, token, sessionId, prompt, fetchImpl = fetch,
                                  pollIntervalMs = 2000, logger = console}) {
  const url = new URL(baseUrl)
  if (url.protocol !== 'http:' || !['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname) ||
      url.username || url.password || url.pathname !== '/' || url.search || url.hash) {
    throw new Error('Tree 桌面插件需要本机 HTTP 服务地址')
  }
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
    const response = await fetchImpl(new URL(path, hostOrigin(runtimeFile, url)).href, {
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
      const key = requestIdFor(expected)
      if (offered?.key === key && offered.sent) return
      const generation = offered?.key === key ? offered.generation : 0
      const requestId = generation ? key + ':retry:' + generation : key
      offered = {key, generation, expected, requestId, sent: false, task: null}
      const text = buildPrompt(expected, topology)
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
    if (turn.quota && !turn.expected.task_id.startsWith("mail-") && !turn.returned && !pendingResult) {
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
    if (current && !upstream && ['/delegate','/delegate-many','/dispatch-task','/graph/request'].includes(path)) {
      throw new Error('委托回合须先领取任务，结束阶段后不能继续派发')
    }
    if (path === '/task-updates' && !body.task_id) throw new Error('请提供要读取更新的 Tree 任务 ID')
    const reply = await request('/sessions' + path, body)
    if (path === '/load-skill') return nativeSkill(reply)
    if (current && ((path === '/wait-updates' && reply.status === 'waiting_subtask') ||
        (path === '/node-control' && body.action === 'suspend'))) current.returned = true
    return reply
  }

  async function run() {
    try {
      await pollOnce()
    } catch (error) {
      if (!stopSignal.signal.aborted) logger.warn?.('[tree-desktop-node]', error.message)
    } finally {
      if (!stopSignal.signal.aborted) timer = setTimeout(run, pollIntervalMs)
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

export function apply(ctx, config = {}) {
  if (!config.stateDirectory && !config.stateFiles?.length) throw new Error('Tree 桌面插件缺少状态目录')
  const pollers = new Map()
  function discover() {
    const files = [...(config.stateFiles || [])]
    for (const dir of stateDirectories(config.stateDirectory)) {
      try {
        for (const name of readdirSync(dir)) {
          if (/^desktop-[a-f0-9]+\.json$/.test(name)) files.push(join(dir, name))
        }
      } catch (error) {
        if (error.code !== 'ENOENT') console.warn('[tree-desktop-node]', error.message)
      }
    }
    for (const path of files) {
      try {
        const {tree, dsh} = JSON.parse(readFileSync(path, 'utf8'))
        if (!tree?.token || !dsh?.session_id || dsh.require_existing_session !== true ||
            dsh.desktop_native !== true || pollers.has(dsh.session_id)) continue
        const poller = createTreePoller({
          runtimeFile: config.baseUrl ? undefined : tree.runtime_file,
          baseUrl: config.baseUrl ?? tree.base_url ?? 'http://127.0.0.1:18765', token: tree.token, sessionId: dsh.session_id,
          pollIntervalMs: config.pollIntervalMs,
          prompt: (request, signal) => ctx.sessionController.prompt(request, signal),
        })
        pollers.set(dsh.session_id, poller)
        poller.start()
      } catch (error) {
        console.warn('[tree-desktop-node]', error.message)
      }
    }
  }
  const toolOutput = {schema: {type: 'string'}, render: (_args, text) => [{type: 'text', text}]}
  const when = ({agent}) => Boolean(pollers.get(agent?.id)?.inTreeTurn)
  const register = (name, description, properties, execute, required = Object.keys(properties),
    available = when) => ctx.tools.register({
    name, description, output: toolOutput,
    parameters: {type: 'object', properties, required, additionalProperties: false},
    async execute(args, context) {
      if (!available(context)) throw new Error('当前回合未获授权调用该 Tree 工具')
      return JSON.stringify(await execute(pollers.get(context.agent.id), args))
    },
  }, {when: available})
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
      schema.required, allowUserTurn ? ({agent}) => pollers.has(agent?.id) : when)
  }
  ctx.on('session/event', (session, event) => pollers.get(session.id)?.observe(session, event))
  ctx.effect(() => {
    discover()
    const stopPulse = adapterPulse(config.stateDirectory)
    const timer = setInterval(discover, 2000)
    return () => {
      stopPulse()
      clearInterval(timer)
      for (const poller of pollers.values()) poller.stop()
      pollers.clear()
    }
  })
}
