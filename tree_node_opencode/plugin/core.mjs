/**
 * Server-side Tree adapter for a single, existing OpenCode session.
 *
 * The OpenCode server loads this module as a plugin.  It polls the Tree node's
 * pending stage, enqueues one wake-up message with `delivery: "queue"`, then
 * exposes two tools.  The model calls `tree_claim_task` only after the wake-up
 * turn actually starts, and sends the matching result with `tree_return_task`.
 *
 * This file has no dependency on the OpenCode SDK so the queue/claim/result
 * state machine can be unit-tested with a fake host.
 */
import { randomUUID } from "node:crypto"
import { appendFileSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs"
import { dirname, isAbsolute, join, resolve } from "node:path"
import { encodeSessionRequest, collaborationWake, nativeSkill, quotaError, quotaReset, taskTools } from "../../agent_harness/tree_task_tools.mjs"

export const DEFAULT_BASE_URL = "http://127.0.0.1:8000"
export const DEFAULT_STATE_FILE = "data/tree-node-opencode/state.json"
export const MAX_CONTENT = 16000
export const RESULT_STATUSES = ["completed", "failed", "declined", "needs_clarification"]

const TERMINAL_EVENTS = new Set([
  "session.execution.succeeded",
  "session.execution.failed",
  "session.execution.interrupted",
])
const WATCHED_EVENTS = [
  "session.inbox.delivered",
  "session.execution.started",
  ...TERMINAL_EVENTS,
  "session.idle",
]

export function requestIdFor(expected) {
  return `tree:${expected.task_id}:${expected.attempt}:${expected.stage}`
}

export function wakeIdFor(expected, generation) {
  const task = String(expected.task_id).replace(/[^A-Za-z0-9_-]/g, "_").slice(0, 96)
  return `msg_tree_${task}_${expected.attempt}_${expected.stage}_${generation}`
}

export function buildWakePrompt(expected, topology) {
  if (expected.task_id.startsWith("mail-")) return collaborationWake(expected, topology)
  if (expected.task_id.startsWith("board-")) return collaborationWake(expected, topology)
  return collaborationWake(expected, topology) +
    "\n在 OpenCode Code Mode 下通过 execute 调用同名工具，例如 console.log(await tools.tree_claim_task({}))，回传用 tools.tree_return_task({status, content})。"
}

export function assertLocalTreeUrl(baseUrl) {
  const url = new URL(baseUrl)
  if (url.protocol !== "http:" || !["127.0.0.1", "localhost", "[::1]"].includes(url.hostname) ||
      url.username || url.password || url.pathname !== "/" || url.search || url.hash) {
    throw new Error("Tree 适配器需要本机 HTTP 服务地址（例如 http://127.0.0.1:8000）")
  }
  return url
}

export function resolveStatePath(stateFile, workspace) {
  const value = String(stateFile || DEFAULT_STATE_FILE)
  return isAbsolute(value) ? value : resolve(workspace, value)
}

export function readStateFile(path) {
  try {
    const raw = readFileSync(path, "utf8")
    if (!raw.trim()) return {}
    const data = JSON.parse(raw)
    if (!data || typeof data !== "object" || Array.isArray(data)) {
      throw new Error("状态文件必须是 JSON 对象")
    }
    return data
  } catch (error) {
    if (error.code === "ENOENT") return {}
    throw error
  }
}

export function writeStateFile(path, state) {
  mkdirSync(dirname(path), { recursive: true })
  const temporary = `${path}.${process.pid}.${randomUUID()}.tmp`
  writeFileSync(temporary, JSON.stringify(state, null, 2), "utf8")
  try {
    renameSync(temporary, path)
  } catch {
    // Windows may refuse to replace an existing file while another process has
    // it open.  The state is small, so fall back to an in-place write.
    writeFileSync(path, JSON.stringify(state, null, 2), "utf8")
  }
}

function normalizePending(value) {
  if (!value || typeof value !== "object") return null
  const payload = value.payload && typeof value.payload === "object" ? value.payload : value
  if (!payload.task_id || !payload.attempt || !payload.stage || !payload.status || !payload.content) return null
  return {
    task_id: String(payload.task_id),
    attempt: Number(payload.attempt),
    stage: Number(payload.stage),
    status: String(payload.status),
    ...(Number.isFinite(payload.reset_at) ? {reset_at: payload.reset_at} : {}),
    content: String(payload.content),
  }
}

export function sameDirectory(left, right) {
  try {
    return resolve(left).toLowerCase() === resolve(right).toLowerCase()
  } catch {
    return false
  }
}

export function createRuntime({ ctx, options = {}, installTools = true, fetchImpl = fetch, logger = console,
                                clock = () => Date.now(), timers = {} }) {
  const setIntervalFn = timers.setInterval ?? setInterval
  const clearIntervalFn = timers.clearInterval ?? clearInterval
  const setTimeoutFn = timers.setTimeout ?? setTimeout

  const workspace = ctx.location?.directory ?? process.cwd()
  const projectRoot = ctx.location?.project?.canonical || workspace
  const statePath = resolveStatePath(options.stateFile, projectRoot)
  let state = readStateFile(statePath)
  const tree = state.tree && typeof state.tree === "object" ? state.tree : {}
  const conversation = state.opencode && typeof state.opencode === "object" ? state.opencode : {}
  const logPath = options.logFile
    ? resolveStatePath(options.logFile, projectRoot)
    : join(dirname(statePath), "plugin.log")

  const token = String(tree.token || "")
  const nativeSessionId = String(conversation.session_id || "")
  const baseUrl = String(options.baseUrl || tree.base_url || DEFAULT_BASE_URL)
  const url = assertLocalTreeUrl(baseUrl)
  const expectedWorkspace = options.workspace || conversation.workspace
  if (expectedWorkspace && !sameDirectory(workspace, expectedWorkspace)) {
    // The project config is inherited by nested directories.  Only the
    // location that owns the selected session may run the adapter.
    return {
      start: async () => () => {},
      stop() {},
      pollOnce: async () => {},
      observe() {},
      claim: async () => ({ task: null }),
      returnResult: async () => ({ status: "buffered" }),
      flushResult: async () => null,
      retryPending: async () => {},
      get offered() { return null },
      get turn() { return null },
      get pendingResult() { return null },
      get online() { return false },
      get statePath() { return statePath },
      get nativeSessionId() { return nativeSessionId },
      get treeSessionId() { return tree.session_id },
      get baseUrl() { return url.origin },
    }
  }
  if (!token) throw new Error(`Tree 状态文件缺少凭据：${statePath}。请先运行 python -m tree_node_opencode`)
  if (!/^ses/.test(nativeSessionId)) {
    throw new Error(`Tree 状态文件缺少 OpenCode 原会话 ID：${statePath}`)
  }

  const pollIntervalMs = Math.max(500, Number(options.pollIntervalMs ?? 2000))
  const presenceIntervalMs = Math.max(1000, Number(options.presenceIntervalMs ?? 5000))
  const retryIntervalMs = Math.max(500, Number(options.retryIntervalMs ?? 2000))
  const maxWakeAttempts = Math.max(1, Number(options.maxWakeAttempts ?? 8))
  const queueUserMessages = options.queueUserMessages !== false
  const lease = randomUUID()

  let started = false
  let stopped = false
  let online = false
  let presenceWarned = false
  let pollTimer = null
  let presenceTimer = null
  let retryTimer = null
  let eventController = null
  let polling = false
  let flushing = null
  let offered = null
  let turn = null
  let pendingResult = normalizePending(state.pending_result)
  let currentWake = state.opencode_runtime?.current_wake && typeof state.opencode_runtime.current_wake === "object"
    ? state.opencode_runtime.current_wake
    : null
  let lastPollLogAt = 0
  const wakeCapNotified = new Set()

  function log(message, extra) {
    const line = { at: new Date().toISOString(), level: "info", message, extra }
    try {
      mkdirSync(dirname(logPath), { recursive: true })
      appendFileSync(logPath, JSON.stringify(line) + "\n")
    } catch {}
    if (extra === undefined) logger.info?.(`[tree-opencode] ${message}`)
    else logger.info?.(`[tree-opencode] ${message}`, extra)
  }

  function warn(message, error) {
    const line = { at: new Date().toISOString(), level: "warn", message, error: error?.message ?? String(error ?? "") }
    try {
      mkdirSync(dirname(logPath), { recursive: true })
      appendFileSync(logPath, JSON.stringify(line) + "\n")
    } catch {}
    logger.warn?.(`[tree-opencode] ${message}`, error?.message ?? error ?? "")
  }

  function saveState(mutator) {
    const latest = readStateFile(statePath)
    mutator(latest)
    writeStateFile(statePath, latest)
    state = latest
  }

  function persistPending(value) {
    pendingResult = value
    saveState((latest) => {
      if (value) {
        latest.pending_result = value
        latest.pending_result_at = clock()
      } else {
        delete latest.pending_result
        delete latest.pending_result_at
      }
    })
  }

  function persistCurrentWake(extra = {}) {
    if (!offered) return
    currentWake = {
      key: offered.key,
      wake_id: offered.wakeId,
      generation: offered.generation,
      delivered: Boolean(offered.delivered),
      claimed: Boolean(offered.claimed),
      returned: Boolean(offered.returned),
      updated_at: clock(),
      ...extra,
    }
    saveState((latest) => {
      latest.opencode_runtime = { ...(latest.opencode_runtime || {}), current_wake: currentWake }
    })
  }

  function serviceSkill(skill) {
    const value = nativeSkill(skill)
    if (!options.serviceId) return value
    if (options.serviceId?.startsWith("release")) {
      value.native_tools = Object.fromEntries(Object.entries(value.native_tools)
        .filter(([key]) => !key.startsWith("board_")))
    }
    return {...value, tree_service: options.serviceId}
  }

  async function treeRequest(path, body) {
    if (options.serviceId?.startsWith("release")) {
      if (path.startsWith("/sessions/board/"))
        throw new Error("发行版不提供此工具，请按 tree_load_skill 的 native_tools 操作")
      if (body?.board_refs)
        throw new Error("发行版不支持黑板字段")
    }
    const response = await fetchImpl(new URL(path, url).href, {
      method: path === "/sessions/inbox" ? "GET" : "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: path === "/sessions/inbox" ? undefined : encodeSessionRequest(path, body),
      redirect: "error",
      signal: AbortSignal.timeout(5000),
    })
    const raw = await response.text()
    let data = {}
    if (raw) {
      try {
        data = JSON.parse(raw)
      } catch {
        data = {}
      }
    }
    if (!response.ok) {
      const error = new Error(`Tree ${path} HTTP ${response.status}${data.error ? `: ${data.error}` : ""}`)
      error.status = response.status
      throw error
    }
    return data
  }

  async function heartbeat(active = true) {
    try {
      await treeRequest("/sessions/presence", { lease, active })
      online = active
      presenceWarned = false
    } catch (error) {
      online = false
      if (!presenceWarned) {
        warn("Tree 在线状态上报失败，将重试", error)
        presenceWarned = true
      }
    }
  }

  function observedSession(event) {
    return event?.data?.sessionID === nativeSessionId
  }

  function observe(event) {
    if (!observedSession(event)) return
    if (event.type === "session.inbox.delivered") {
      if (offered && event.data?.inboxID === offered.wakeId) {
        offered.delivered = true
        offered.deliveredAt = clock()
        turn = offered
        persistCurrentWake()
        log("Tree 唤醒消息已进入原会话回合", { wake_id: offered.wakeId })
      }
      return
    }
    if (event.type === "session.execution.started") {
      if (!turn && offered?.delivered) turn = offered
      return
    }
    if (turn && quotaError(event.data?.error)) turn.quota = quotaReset(event.data.error)
    if (TERMINAL_EVENTS.has(event.type) || event.type === "session.idle") finishTurn()
  }

  function finishTurn() {
    if (!turn) return
    const finished = turn
    turn = null
    if (finished.quota && !finished.expected.task_id.startsWith("mail-") && !finished.expected.task_id.startsWith("board-") && !finished.returned && !pendingResult) {
      persistPending({ ...finished.expected, ...finished.quota, status: "suspended", content: "usage_limit_exceeded" })
      void flushResult().catch((error) => warn("暂停通知暂未送达", error))
    } else if (finished.claimed && !finished.returned && !pendingResult) {
      const payload = {
        task_id: finished.expected.task_id,
        attempt: finished.expected.attempt,
        stage: finished.expected.stage,
        status: "failed",
        content: "OpenCode 回合已结束，但没有回传 Tree 结果。",
      }
      log("Tree 回合结束但未回包，自动回传 failed", { task_id: payload.task_id, stage: payload.stage })
      persistPending(payload)
      void flushResult().catch((error) => warn("自动失败回包暂未送达", error))
    }
    if (offered === finished) offered = null
    persistCurrentWake({ finished_at: clock() })
  }

  function issueWake(expected) {
    const key = requestIdFor(expected)
    let generation = 0
    if (currentWake?.key === key) generation = Number(currentWake.generation || 0) + 1
    const rawId = wakeIdFor(expected, generation)
    const wakeId = options.serviceId ? rawId.replace("msg_tree_", "msg_tree_" + options.serviceId + "_") : rawId
    offered = {
      expected,
      key,
      wakeId,
      generation,
      delivered: false,
      claimed: false,
      returned: false,
      task: null,
      offeredAt: clock(),
    }
    persistCurrentWake()
    return offered
  }

  async function offer(expected, topology) {
    const active = issueWake(expected)
    let item
    try {
      item = await ctx.session.prompt({
        sessionID: nativeSessionId,
        text: (options.serviceId ? "【服务 " + options.serviceId + "】" : "") + buildWakePrompt(expected, topology),
        delivery: "queue",
        id: active.wakeId,
        metadata: {
          tree: {
            task_id: expected.task_id,
            attempt: expected.attempt,
            stage: expected.stage,
            wake_generation: active.generation,
          },
        },
      })
    } catch (error) {
      if (offered === active) offered = null
      throw error
    }
    const inbox = item?.data ?? item
    if (inbox?.id) active.wakeId = inbox.id
    persistCurrentWake()
    log("已将 Tree 唤醒消息排入原会话队列", {
      task_id: expected.task_id, attempt: expected.attempt, stage: expected.stage,
      wake_id: active.wakeId, generation: active.generation,
    })
  }

  async function pollOnce() {
    if (stopped || polling) return
    polling = true
    try {
      if (pendingResult) {
        try {
          await flushResult()
        } catch (error) {
          warn("未送达回包仍待重试", error)
        }
      }
      const pending = await treeRequest("/sessions/pending", { native_session_id: nativeSessionId })
      await heartbeat(true)
      if (clock() - lastPollLogAt >= 30_000) {
        lastPollLogAt = clock()
        log("Tree 轮询正常", { has_pending: Boolean(pending?.expected) })
      }
      if (stopped || turn || offered || pendingResult) return
      const expected = pending?.expected
      if (!expected?.task_id) return
      const key = requestIdFor(expected)
      if (currentWake?.key === key && Number(currentWake.generation ?? -1) + 1 >= maxWakeAttempts) {
        if (!wakeCapNotified.has(key)) {
          wakeCapNotified.add(key)
          warn(`同一委托已排队 ${maxWakeAttempts} 次唤醒仍未领取，停止继续排队：${expected.task_id}`)
        }
        return
      }
      log("发现待领取的 Tree 任务", expected)
      await offer(expected, pending.topology)
    } catch (error) {
      warn("领取排队状态失败，将重试", error)
    } finally {
      polling = false
    }
  }

  async function flushResult() {
    if (flushing) return flushing
    if (!pendingResult) return null
    const payload = pendingResult
    flushing = (async () => {
      try {
        const receipt = await treeRequest("/sessions/result", payload)
        if ((receipt?.status !== "buffered" || receipt.auto_retry === true) && pendingResult === payload) {
          persistPending(null)
          log(receipt?.auto_retry ? "Tree 宿主已接管暂存回包" : "Tree 回包已送达",
              { task_id: payload.task_id, stage: payload.stage, status: receipt?.status })
        }
        return receipt
      } catch (error) {
        if ([400, 403, 409].includes(error.status) && pendingResult === payload) {
          warn("Tree 拒绝了该回包，停止重试", error)
          persistPending(null)
        }
        throw error
      } finally {
        flushing = null
      }
    })()
    return flushing
  }

  async function retryPending() {
    if (stopped || !pendingResult || flushing) return
    try {
      const receipt = await flushResult()
      if (pendingResult && receipt?.status === "buffered") {
        log("Tree 回包仍在缓冲，稍后重传", { task_id: pendingResult.task_id })
      }
    } catch (error) {
      if (!stopped) warn("回包重传失败，保留同一份结果", error)
    }
  }

  function requireSession(context) {
    if (context?.sessionID !== nativeSessionId) {
      throw new Error("该工具只能用于已接入 Tree 的 OpenCode 原会话")
    }
  }

  function waitUntil(predicate, timeoutMs) {
    if (predicate()) return Promise.resolve(true)
    return new Promise((resolveWait) => {
      const deadline = clock() + timeoutMs
      const tick = () => {
        if (predicate()) return resolveWait(true)
        if (clock() >= deadline) return resolveWait(false)
        setTimeoutFn(tick, 50)
      }
      setTimeoutFn(tick, 50)
    })
  }

  async function claim(context) {
    requireSession(context)
    const active = turn || offered
    if (!active) throw new Error("当前没有待领取的 Tree 委托")
    if (!active.delivered) {
      log("等待唤醒消息进入本回合", { wake_id: active.wakeId })
      await waitUntil(() => active.delivered, 3000)
    }
    if (!active.delivered) {
      return { task: null, reason: "wake_not_started" }
    }
    if (active.claimed) return {task: {...active.task, skill: serviceSkill(active.task.skill)}}
    const reply = await treeRequest("/sessions/claim", { expected: active.expected, include_skill: true })
    if (!reply?.task) {
      active.claimMiss = true
      log("Tree 暂不可领取", active.expected)
      return { task: null }
    }
    if (reply.task.kind === "board_wake") {
      active.returned = true
      return {task: {...reply.task, skill: serviceSkill(reply.task.skill)}}
    }
    if (reply.task.kind === "message_wake") {
      active.returned = true
      return {task: {...reply.task, skill: serviceSkill(reply.task.skill)}}
    }
    active.task = reply.task
    active.claimed = true
    persistCurrentWake({ task_id: reply.task.task_id })
    log("已领取 Tree 委托", {
      task_id: reply.task.task_id, attempt: reply.task.attempt, stage: reply.task.stage,
    })
    return {task: {...active.task, skill: serviceSkill(active.task.skill)}}
  }

  async function returnResult({ status, content }, context) {
    requireSession(context)
    const active = turn
    if (!active?.claimed) throw new Error("当前回合没有已领取的 Tree 委托")
    if (active.returned) {
      return { task_id: active.expected.task_id, status: "already_returned" }
    }
    if (!RESULT_STATUSES.includes(status)) throw new Error("Tree 回包状态无效")
    if (typeof content !== "string" || !content.trim()) throw new Error("Tree 回包正文不能为空")
    if (Array.from(content).length > MAX_CONTENT) throw new Error(`Tree 回包正文不能超过 ${MAX_CONTENT} 字符`)
    const payload = {
      task_id: active.expected.task_id,
      attempt: active.expected.attempt,
      stage: active.expected.stage,
      status,
      content: content.trim(),
    }
    active.returned = true
    persistPending(payload)
    persistCurrentWake({ returned: true })
    try {
      const receipt = await flushResult()
      return receipt || { task_id: payload.task_id, status: "buffered" }
    } catch (error) {
      if ([400, 403, 409].includes(error.status)) {
        return { task_id: payload.task_id, status: "rejected", error: error.message }
      }
      warn("回包暂未送达，已持久化，稍后重传同一份结果", error)
      return { task_id: payload.task_id, status: "buffered", error: error.message }
    }
  }

  async function eventLoop() {
    while (!stopped) {
      const controller = new AbortController()
      eventController = controller
      try {
        for await (const event of ctx.event.subscribe({ types: WATCHED_EVENTS, signal: controller.signal })) {
          if (stopped) break
          observe(event)
        }
      } catch (error) {
        if (!stopped) warn("OpenCode 事件流中断，稍后重连", error)
      }
      eventController = null
      if (!stopped) await new Promise((resolveWait) => setTimeoutFn(resolveWait, 2000))
    }
  }

  async function start() {
    if (started) return stop
    const raw = await ctx.session.get({ sessionID: nativeSessionId })
    const session = raw?.data ?? raw
    const directory = session?.location?.directory
    if (directory && !sameDirectory(directory, workspace)) {
      throw new Error(`OpenCode 原会话工作目录 ${directory} 与插件加载目录 ${workspace} 不一致`)
    }
    if (installTools) {
      await registerTreeTools(ctx, () => ({ claim, returnResult, requestExtension, taskTool }))
      await ctx.session.hook("prompt", (event) => {
        if (event.sessionID === nativeSessionId && queueUserMessages) event.delivery = "queue"
      })
    }
    started = true
    log("适配器已启动", {
      state_file: statePath,
      opencode_session_id: nativeSessionId,
      tree_session_id: tree.session_id,
      queue_user_messages: queueUserMessages,
    })
    void eventLoop()
    pollTimer = setIntervalFn(() => void pollOnce(), pollIntervalMs)
    presenceTimer = setIntervalFn(() => void heartbeat(true), presenceIntervalMs)
    retryTimer = setIntervalFn(() => void retryPending(), retryIntervalMs)
    void heartbeat(true)
    void pollOnce()
    return stop
  }

  function stop() {
    if (stopped) return
    stopped = true
    if (pollTimer) clearIntervalFn(pollTimer)
    if (presenceTimer) clearIntervalFn(presenceTimer)
    if (retryTimer) clearIntervalFn(retryTimer)
    eventController?.abort()
    if (online) void heartbeat(false)
    log("适配器已停用", { opencode_session_id: nativeSessionId })
  }

  async function requestExtension(args, context) {
    requireSession(context)
    const active = turn
    if (!active?.claimed || active.returned) throw new Error("当前回合没有已领取的 Tree 委托")
    const reply = await treeRequest("/sessions/extension-request", { ...args, ...active.expected })
    active.returned = true
    persistCurrentWake({ returned: true })
    return reply
  }

  async function taskTool(prepare, args, context, allowUserTurn) {
    requireSession(context)
    const active = turn
    const upstream = active?.claimed && !active.returned ? active.expected : undefined
    if (!upstream && !allowUserTurn) throw new Error("当前回合没有已领取的 Tree 委托")
    const [path, body] = prepare(args, upstream)
    if (active && !upstream && ['/delegate', '/delegate-many', '/dispatch-task', '/graph/request', '/board/schedule'].includes(path)) {
      throw new Error('委托回合须先领取任务，结束阶段后不能继续派发')
    }
    if (path === "/task-updates" && !body.task_id) throw new Error("请提供要读取更新的 Tree 任务 ID")
    const reply = await treeRequest("/sessions" + path, body)
    if (path === "/load-skill") return serviceSkill(reply)
    if (active && ((path === "/wait-updates" && reply.status === "waiting_subtask") ||
        (path === "/node-control" && body.action === "suspend"))) {
      active.returned = true
      persistCurrentWake({ returned: true })
    }
    return reply
  }

  return {
    start,
    stop,
    pollOnce,
    observe,
    claim,
    returnResult,
    requestExtension,
    taskTool,
    flushResult,
    retryPending,
    async bound() { return (await treeRequest("/sessions/inbox")).topology_revision > 0 },
    get offered() { return offered },
    get turn() { return turn },
    get pendingResult() { return pendingResult },
    get online() { return online },
    get statePath() { return statePath },
    get nativeSessionId() { return nativeSessionId },
    get treeSessionId() { return tree.session_id },
    get baseUrl() { return url.origin },
  }
}

export function registerTreeTools(ctx, runtimeFor, services) {
  const output = (value) => ({ content: JSON.stringify(value, null, 2) })
  async function runtime(context, service) {
    const current = await runtimeFor(context?.sessionID, service)
    if (!current) throw new Error("此 OpenCode 原会话尚未接入 Tree")
    return current
  }
  return ctx.tool.transform((editor) => {
    editor.add({
      name: "tree_claim_task",
      description: "收到 Tree 或 Graph 唤醒消息时，领取当前阶段及共享 Skill，先读 task.skill.body。",
      input: { type: "object", properties: {}, required: [], additionalProperties: false },
      options: { codemode: true },
      execute: async (_input, context) => output(await (await runtime(context)).claim(context)),
    })
    editor.add({
      name: "tree_return_task",
      description: "回传当前原会话已领取的 Tree 或 Graph 任务结果。",
      input: {
        type: "object",
        properties: { status: { type: "string", enum: RESULT_STATUSES }, content: { type: "string" } },
        required: ["status", "content"],
        additionalProperties: false,
      },
      options: { codemode: true },
      execute: async (input, context) => output(await (await runtime(context)).returnResult(input, context)),
    })
    editor.add({
      name: "tree_request_time_extension",
      description: "硬截止前向任务发起者申请续跑时间，成功后结束当前回合。",
      input: {
        type: "object", properties: {
          requested_seconds: { type: "integer", minimum: 1 },
          reason: { type: "string", maxLength: 2000 },
          progress: { type: "string", maxLength: 8000 },
        }, required: ["requested_seconds", "reason", "progress"], additionalProperties: false,
      },
      options: { codemode: true },
      execute: async (input, context) => output(await (await runtime(context)).requestExtension(input, context)),
    })
    for (const [name, description, input, prepare, allowUserTurn] of taskTools) {
      const schema = services && allowUserTurn ? {...input, properties: {...input.properties,
        tree_service: {type: "string", description: "同一会话绑定多服务时，手动协作请指定已配置的实例名。自动委托沿用唤醒服务。"}
      }} : input
      editor.add({ name, description, input: schema, options: { codemode: true },
        execute: async ({tree_service, ...args}, context) =>
          output(await (await runtime(context, tree_service)).taskTool(prepare, args, context, allowUserTurn)) })
    }
  })
}
