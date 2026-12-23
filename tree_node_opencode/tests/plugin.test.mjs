import { test } from "node:test"
import assert from "node:assert/strict"
import { createServer } from "node:http"
import { EventEmitter, on } from "node:events"
import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"

import { createRuntime, buildWakePrompt } from "../plugin/core.mjs"
import plugin from "../plugin/index.js"

const SESSION = "ses_plugin_test"
const TOKEN = "tree-test-token"

function listen(server) {
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(server.address().port)))
}

async function readBody(request) {
  const chunks = []
  for await (const chunk of request) chunks.push(chunk)
  const raw = Buffer.concat(chunks).toString("utf8")
  return raw ? JSON.parse(raw) : {}
}

function send(response, status, body) {
  const data = JSON.stringify(body)
  response.writeHead(status, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(data) })
  response.end(data)
}

async function startTree({ pending, result, resultStatus, topology = "tree", bound, auth }) {
  const calls = { pending: 0, claim: 0, result: [], presence: [], graph: [], tree: [] }
  const server = createServer(async (request, response) => {
    const body = await readBody(request)
    if (auth && request.headers.authorization !== "Bearer " + auth) return send(response, 403, {})
    if (bound && request.url === "/sessions/inbox") return send(response, 200, {topology_revision: bound() ? 1 : 0})
    const skill = {name: topology + "-session-collaboration", body: "共享规则"}
    if (request.url === "/sessions/load-skill") return send(response, 200, skill)
    if (request.url === "/sessions/pending") {
      calls.pending += 1
      return send(response, 200, { expected: pending(), topology })
    }
    if (["/sessions/delegate-many", "/sessions/task-children", "/sessions/tree"].includes(request.url)) {
      calls.tree.push({ path: request.url, body })
      return send(response, 200, { status: "ok" })
    }
    if (request.url.startsWith("/sessions/graph/")) {
      calls.graph.push({ path: request.url, body })
      return send(response, 200, request.url.endsWith("/describe")
        ? { graph_id: "test-graph", revision: 3 } : { status: "queued" })
    }
    if (request.url === "/sessions/claim") {
      calls.claim += 1
      return send(response, 200, { task: {
        skill: body.include_skill ? skill : undefined,
        ...(body.expected.task_id.startsWith("mail-") ? {kind:"message_wake"} : {}),
        ...(body.expected.task_id.startsWith("board-") ? {kind:"board_wake"} : {}),
        task_id: body.expected.task_id, attempt: body.expected.attempt, stage: body.expected.stage,
        instruction: "read the top-level file names", context: "test", remaining_seconds: 60, stage_remaining_seconds: 30,
      } })
    }
    if (request.url === "/sessions/result") {
      calls.result.push(body)
      const status = resultStatus ? resultStatus(calls.result.length) : 200
      return send(response, status, result(calls.result.length, body))
    }
    if (request.url === "/sessions/presence") {
      calls.presence.push(body)
      return send(response, 200, { presence: { status: body.active ? "online" : "offline" } })
    }
    send(response, 404, { error: "not found" })
  })
  const port = await listen(server)
  return { server, port, calls }
}

function fakeHost() {
  const tools = new Map()
  const prompts = []
  let hook = null
  const ctx = {
    location: { directory: process.cwd() },
    options: {},
    session: {
      get: async () => ({ id: SESSION, location: { directory: process.cwd() } }),
      prompt: async (input) => {
        prompts.push(input)
        return { id: input.id, sessionID: SESSION, delivery: input.delivery }
      },
      hook: async (_name, handler) => {
        hook = handler
        return { dispose: async () => {} }
      },
    },
    tool: {
      transform: async (callback) => {
        callback({ add: (tool) => tools.set(tool.name, tool) })
      },
    },
    event: {
      subscribe: async function* ({ signal }) {
        await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }))
      },
    },
  }
  return { ctx, tools, prompts, getHook: () => hook }
}

function stateFile(baseUrl, extra = {}) {
  const directory = mkdtempSync(join(tmpdir(), "tree-opencode-test-"))
  const path = join(directory, "state.json")
  writeFileSync(path, JSON.stringify({
    tree: { session_id: "tree-child", token: TOKEN, label: "test", base_url: baseUrl },
    opencode: { session_id: SESSION, workspace: process.cwd() },
    ...extra,
  }))
  return { directory, path }
}

async function waitFor(predicate, timeoutMs = 2000) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (predicate()) return
    await new Promise((resolve) => setTimeout(resolve, 10))
  }
  throw new Error("timed out")
}

test("managed plugin discovers a second original session and routes independently", async () => {
  const one = await startTree({ pending: () => ({ task_id: "one", attempt: 1, stage: 1 }), result: () => ({ status: "completed" }) })
  const two = await startTree({ pending: () => ({ task_id: "two", attempt: 1, stage: 1 }), result: () => ({ status: "completed" }) })
  const files = stateFile(`http://127.0.0.1:${one.port}`)
  const host = fakeHost()
  const events = new EventEmitter()
  host.ctx.event.subscribe = async function* ({ signal }) {
    for await (const [event] of on(events, "tree", { signal })) yield event
  }
  host.ctx.options = { stateDirectory: files.directory }
  const stop = await plugin.setup(host.ctx)
  try {
    await waitFor(() => host.prompts.length === 1)
    const second = "ses_plugin_second"
    writeFileSync(join(files.directory, "desktop-02.json"), JSON.stringify({
      tree: { session_id: "second-node", token: "second-token", base_url: `http://127.0.0.1:${two.port}` },
      opencode: { session_id: second, workspace: process.cwd() },
    }))
    await waitFor(() => host.prompts.length === 2, 4000)
    for (const wake of host.prompts) {
      events.emit("tree", { type: "session.inbox.delivered", data: { sessionID: wake.sessionID, inboxID: wake.id } })
    }
    for (const [sessionID, expected] of [[SESSION, "one"], [second, "two"]]) {
      const reply = await host.tools.get("tree_claim_task").execute({}, { sessionID })
      assert.equal(JSON.parse(reply.content).task.task_id, expected)
      await host.tools.get("tree_return_task").execute({ status: "completed", content: expected }, { sessionID })
    }
    assert.deepEqual(one.calls.result.map(item => item.content), ["one"])
    assert.deepEqual(two.calls.result.map(item => item.content), ["two"])
  } finally {
    stop()
    one.server.close()
    two.server.close()
  }
})

test("a late result rejected by Tree is reported to the original session", async () => {
  const tree = await startTree({
    pending: () => ({ task_id: "expired", attempt: 1, stage: 1 }),
    result: () => ({ error: "task is no longer running" }), resultStatus: () => 409,
  })
  const files = stateFile(`http://127.0.0.1:${tree.port}`)
  const host = fakeHost()
  const runtime = createRuntime({ ctx: host.ctx, options: { stateFile: files.path } })
  try {
    await runtime.start()
    await waitFor(() => host.prompts.length === 1)
    runtime.observe({ type: "session.inbox.delivered", data: { sessionID: SESSION, inboxID: host.prompts[0].id } })
    await runtime.claim({ sessionID: SESSION })
    const receipt = await runtime.returnResult({ status: "completed", content: "late output" }, { sessionID: SESSION })
    assert.equal(receipt.status, "rejected")
    assert.equal(runtime.pendingResult, null)
    assert.equal(tree.calls.result.length, 1)
  } finally {
    runtime.stop()
    tree.server.close()
  }
})

test("prompt hook queues user messages only for the bound session", async () => {
  const tree = await startTree({ pending: () => null, result: () => ({}) })
  const files = stateFile(`http://127.0.0.1:${tree.port}`)
  const host = fakeHost()
  const runtime = createRuntime({
    ctx: host.ctx,
    options: { stateFile: files.path, pollIntervalMs: 10_000, presenceIntervalMs: 10_000, retryIntervalMs: 10_000 },
    timers: { setInterval: () => 0, clearInterval: () => {} },
  })
  try {
    await runtime.start()
    assert.equal(host.tools.get("tree_claim_task").options.codemode, true)
    assert.equal(host.tools.get("tree_return_task").options.codemode, true)
    const hook = host.getHook()
    assert.equal(typeof hook, "function")
    const bound = { sessionID: SESSION, delivery: "steer" }
    hook(bound)
    assert.equal(bound.delivery, "queue")
    const other = { sessionID: "ses_other", delivery: "steer" }
    hook(other)
    assert.equal(other.delivery, "steer")
  } finally {
    runtime.stop()
    tree.server.close()
  }
})

test("queue wake, claim after delivery, and return the matching result", async () => {
  const expected = { task_id: "task-1", attempt: 1, stage: 1 }
  let offered = false
  const tree = await startTree({
    pending: () => (offered ? null : ((offered = true), expected)),
    result: () => ({ task_id: "task-1", status: "completed" }),
  })
  const files = stateFile(`http://127.0.0.1:${tree.port}`)
  const host = fakeHost()
  const runtime = createRuntime({
    ctx: host.ctx,
    options: { stateFile: files.path, pollIntervalMs: 10_000, presenceIntervalMs: 10_000, retryIntervalMs: 10_000 },
    timers: { setInterval: () => 0, clearInterval: () => {} },
  })
  try {
    await runtime.start()
    await waitFor(() => host.prompts.length === 1)
    assert.equal(host.prompts[0].delivery, "queue")
    assert.equal(host.prompts[0].sessionID, SESSION)
    assert.match(host.prompts[0].id, /^msg_/)
    assert.match(host.prompts[0].text, /tools\.tree_claim_task/)
    assert.match(host.prompts[0].text, /tools\.tree_return_task/)

    const before = await host.tools.get("tree_claim_task").execute({}, { sessionID: SESSION })
    assert.equal(JSON.parse(before.content).task, null, "claim before the wake is delivered must not claim")

    runtime.observe({ type: "session.inbox.delivered", data: { sessionID: SESSION, inboxID: host.prompts[0].id } })
    const claimed = JSON.parse((await host.tools.get("tree_claim_task").execute({}, { sessionID: SESSION })).content)
    assert.equal(claimed.task.task_id, "task-1")
    assert.equal(claimed.task.skill.native_tools.delegate_many, "tree_delegate_many")
    assert.equal(claimed.task.skill.body, "共享规则")
    assert.doesNotMatch(host.prompts[0].text, /共享规则/)
    assert.equal(claimed.task.instruction, "read the top-level file names")

    const content = "README.md\n同 Harness 多 Agent 通信原型"
    const returned = JSON.parse((await host.tools.get("tree_return_task").execute(
      { status: "completed", content }, { sessionID: SESSION })).content)
    assert.equal(returned.status, "completed")
    assert.equal(tree.calls.result.length, 1)
    assert.deepEqual(tree.calls.result[0], {
      task_id: "task-1", attempt: 1, stage: 1, status: "completed", content,
    })
    assert.equal(runtime.pendingResult, null)
  } finally {
    runtime.stop()
    tree.server.close()
  }
})

test("Hybrid wake uses the shared mixed topology skill", () => {
  assert.match(buildWakePrompt({task_id: "x", stage: 1, attempt: 1}, "hybrid"), /Hybrid 协作请求/)
})

test("Tree root and middle can delegate directly from their native user turn", async () => {
  const tree = await startTree({pending: () => null})
  const files = stateFile(`http://127.0.0.1:${tree.port}`)
  const host = fakeHost()
  const runtime = createRuntime({ ctx: host.ctx, options: { stateFile: files.path },
    timers: { setInterval: () => 0, clearInterval: () => {} } })
  const invoke = (name, args) => host.tools.get(name).execute(args, { sessionID: SESSION })
  try {
    await runtime.start()
    await invoke("tree_list_children", {})
    await invoke("tree_configure", {revision: 1, template: "star"})
    const tasks = ["a", "b"].map(child_id => ({child_id, binding_id: child_id, instruction: "test"}))
    await invoke("tree_delegate_many", {tasks, request_id: "direct", topology_revision: 2})
    assert.deepEqual(tree.calls.tree.map(r => r.path), ["/sessions/task-children", "/sessions/tree", "/sessions/delegate-many"])
    assert.deepEqual(tree.calls.tree.at(-1).body, {tasks, request_id: "direct", topology_revision: 2, background: false})
  } finally {
    runtime.stop()
    tree.server.close()
  }
})

test("Graph tools bind the native session and add upstream only after claim", async () => {
  const expected = { task_id: "graph-task", attempt: 1, stage: 2 }
  const tree = await startTree({ topology: "graph", pending: () => expected,
    result: () => ({ status: "completed" }) })
  const files = stateFile(`http://127.0.0.1:${tree.port}`)
  const host = fakeHost()
  const runtime = createRuntime({ ctx: host.ctx, options: { stateFile: files.path },
    timers: { setInterval: () => 0, clearInterval: () => {} } })
  const invoke = async (tool, args, sessionID = SESSION) =>
    JSON.parse((await host.tools.get(tool).execute(args, { sessionID })).content)
  try {
    await runtime.start()
    await waitFor(() => host.prompts.length === 1)
    assert.match(host.prompts[0].text, /Graph 协作请求/)
    assert.match(host.prompts[0].text, /tree_claim_task/)
    await assert.rejects(invoke("tree_load_skill", {}, "other-session"))
    const loaded = await invoke("tree_load_skill", {})
    assert.equal(loaded.native_tools.request_collaboration, "graph_request")
    await assert.rejects(invoke("graph_get", {}, "other-session"))
    const route = await invoke("graph_get", {})
    const args = { ...route, request_id: "first", tasks: [{ peer_id: "peer", instruction: "校对" }] }
    await invoke("graph_request", args)
    assert.deepEqual(tree.calls.graph.at(-1).body, args)
    runtime.observe({ type: "session.inbox.delivered", data: { sessionID: SESSION, inboxID: host.prompts[0].id } })
    assert.deepEqual((await invoke("tree_claim_task", {})).task.skill, loaded)
    await invoke("graph_request", { ...args, request_id: "nested" })
    assert.deepEqual(tree.calls.graph.at(-1).body, { ...args, request_id: "nested", upstream: expected })
    await invoke("graph_send", { ...route, peer_id: "peer", text: "额外说明", request_id: "message" })
    assert.equal(tree.calls.graph.at(-1).body.broadcast, false)
    await invoke("tree_return_task", { status: "completed", content: "已校对" })
    assert.deepEqual(tree.calls.result[0], { ...expected, status: "completed", content: "已校对" })
  } finally {
    runtime.stop()
    tree.server.close()
  }
})

test("a user turn in progress does not get claimed or answered by the Tree adapter", async () => {
  const expected = { task_id: "task-2", attempt: 1, stage: 1 }
  let pending = false
  const tree = await startTree({
    pending: () => (pending ? null : ((pending = true), expected)),
    result: () => ({ task_id: "task-2", status: "completed" }),
  })
  const files = stateFile(`http://127.0.0.1:${tree.port}`)
  const host = fakeHost()
  const runtime = createRuntime({
    ctx: host.ctx,
    options: { stateFile: files.path, pollIntervalMs: 10_000, presenceIntervalMs: 10_000, retryIntervalMs: 10_000 },
    timers: { setInterval: () => 0, clearInterval: () => {} },
  })
  try {
    await runtime.start()
    await waitFor(() => host.prompts.length === 1)
    runtime.observe({ type: "session.execution.started", data: { sessionID: SESSION } })
    const denied = JSON.parse((await host.tools.get("tree_claim_task").execute({}, { sessionID: SESSION })).content)
    assert.equal(denied.task, null)
    assert.equal(denied.reason, "wake_not_started")
    runtime.observe({ type: "session.execution.succeeded", data: { sessionID: SESSION } })
    assert.equal(tree.calls.result.length, 0)
    assert.equal(runtime.offered.delivered, false)
  } finally {
    runtime.stop()
    tree.server.close()
  }
})

test("host-owned FIFO clears the parked result and suppresses retries", async () => {
  const expected = { task_id: "task-3", attempt: 1, stage: 1 }
  const tree = await startTree({
    pending: () => expected,
    result: () => ({ task_id: expected.task_id, status: "buffered", auto_retry: true }),
  })
  const files = stateFile(`http://127.0.0.1:${tree.port}`)
  const host = fakeHost()
  const runtime = createRuntime({
    ctx: host.ctx, options: { stateFile: files.path },
    timers: { setInterval: () => 0, clearInterval: () => {} },
  })
  try {
    await runtime.start()
    await waitFor(() => host.prompts.length === 1)
    runtime.observe({ type: "session.inbox.delivered", data: { sessionID: SESSION, inboxID: host.prompts[0].id } })
    await runtime.claim({ sessionID: SESSION })
    const receipt = await runtime.returnResult({status: "completed", content: "queued"}, {sessionID: SESSION})
    assert.equal(receipt.auto_retry, true)
    await runtime.retryPending()
    assert.equal(tree.calls.result.length, 1)
    assert.equal(runtime.pendingResult, null)
    assert.ok(!JSON.parse(readFileSync(files.path, "utf8")).pending_result)
  } finally {
    runtime.stop()
    tree.server.close()
  }
})

test("buffered result is persisted and retried byte-for-byte without another prompt", async () => {
  const expected = { task_id: "task-3", attempt: 1, stage: 1 }
  let pending = false
  const tree = await startTree({
    pending: () => (pending ? null : ((pending = true), expected)),
    result: (count) => (count < 3 ? { task_id: "task-3", status: "buffered" } : { task_id: "task-3", status: "completed" }),
  })
  const files = stateFile(`http://127.0.0.1:${tree.port}`)
  const host = fakeHost()
  const runtime = createRuntime({
    ctx: host.ctx,
    options: { stateFile: files.path, pollIntervalMs: 10_000, presenceIntervalMs: 10_000, retryIntervalMs: 10_000 },
    timers: { setInterval: () => 0, clearInterval: () => {} },
  })
  try {
    await runtime.start()
    await waitFor(() => host.prompts.length === 1)
    runtime.observe({ type: "session.inbox.delivered", data: { sessionID: SESSION, inboxID: host.prompts[0].id } })
    await host.tools.get("tree_claim_task").execute({}, { sessionID: SESSION })
    const first = JSON.parse((await host.tools.get("tree_return_task").execute(
      { status: "completed", content: "same payload" }, { sessionID: SESSION })).content)
    assert.equal(first.status, "buffered")
    assert.ok(readFileSync(files.path, "utf8").includes("same payload"))
    assert.equal(tree.calls.result.length, 1)

    await runtime.retryPending()
    await runtime.retryPending()
    assert.equal(tree.calls.result.length, 3)
    assert.deepEqual(tree.calls.result[0], tree.calls.result[1])
    assert.deepEqual(tree.calls.result[1], tree.calls.result[2])
    assert.equal(host.prompts.length, 1, "retry must not enqueue another prompt")
    assert.equal(runtime.pendingResult, null)
  } finally {
    runtime.stop()
    tree.server.close()
  }
})

test("HTTP 503 on result keeps the same payload and does not re-run the model", async () => {
  const expected = { task_id: "task-5", attempt: 1, stage: 1 }
  let pending = false
  const tree = await startTree({
    pending: () => (pending ? null : ((pending = true), expected)),
    resultStatus: (count) => (count < 3 ? 503 : 200),
    result: (count, body) => (count < 3 ? { error: "injected" } : { task_id: body.task_id, status: "completed" }),
  })
  const files = stateFile(`http://127.0.0.1:${tree.port}`)
  const host = fakeHost()
  const runtime = createRuntime({
    ctx: host.ctx,
    options: { stateFile: files.path, pollIntervalMs: 10_000, presenceIntervalMs: 10_000, retryIntervalMs: 10_000 },
    timers: { setInterval: () => 0, clearInterval: () => {} },
  })
  try {
    await runtime.start()
    await waitFor(() => host.prompts.length === 1)
    runtime.observe({ type: "session.inbox.delivered", data: { sessionID: SESSION, inboxID: host.prompts[0].id } })
    await host.tools.get("tree_claim_task").execute({}, { sessionID: SESSION })
    const first = JSON.parse((await host.tools.get("tree_return_task").execute(
      { status: "completed", content: "retry me" }, { sessionID: SESSION })).content)
    assert.equal(first.status, "buffered")
    assert.equal(tree.calls.result.length, 1)
    await runtime.retryPending()
    await runtime.retryPending()
    assert.equal(tree.calls.result.length, 3)
    assert.deepEqual(tree.calls.result[0], tree.calls.result[1])
    assert.deepEqual(tree.calls.result[1], tree.calls.result[2])
    assert.equal(host.prompts.length, 1)
    assert.equal(runtime.pendingResult, null)
  } finally {
    runtime.stop()
    tree.server.close()
  }
})

test("a parked result is restored after restart and re-sent without running the model", async () => {  const tree = await startTree({ pending: () => null, result: () => ({ task_id: "task-4", status: "completed" }) })
  const files = stateFile(`http://127.0.0.1:${tree.port}`, {
    pending_result: { task_id: "task-4", attempt: 1, stage: 1, status: "completed", content: "restored payload" },
  })
  const host = fakeHost()
  const runtime = createRuntime({
    ctx: host.ctx,
    options: { stateFile: files.path, pollIntervalMs: 10_000, presenceIntervalMs: 10_000, retryIntervalMs: 10_000 },
    timers: { setInterval: () => 0, clearInterval: () => {} },
  })
  try {
    await runtime.start()
    // The HTTP handler observes the request before the adapter receives the receipt.
    await waitFor(() => tree.calls.result.length >= 1 && runtime.pendingResult === null)
    assert.deepEqual(tree.calls.result[0], {
      task_id: "task-4", attempt: 1, stage: 1, status: "completed", content: "restored payload",
    })
    assert.equal(runtime.pendingResult, null)
  } finally {
    runtime.stop()
    tree.server.close()
  }
})

test("explicit usage limit suspends the corresponding stage", async () => {
  const expected = { task_id: "task-limit", attempt: 1, stage: 1 }
  const tree = await startTree({pending: () => expected, result: () => ({status: "suspended"})})
  const files = stateFile(`http://127.0.0.1:${tree.port}`)
  const host = fakeHost()
  const runtime = createRuntime({ctx: host.ctx, options: {stateFile: files.path},
    timers: {setInterval: () => 0, clearInterval: () => {}}})
  try {
    await runtime.start()
    await waitFor(() => host.prompts.length === 1)
    runtime.observe({type: "session.inbox.delivered", data: {sessionID: SESSION, inboxID: host.prompts[0].id}})
    await runtime.claim({sessionID: SESSION})
    runtime.observe({type: "session.execution.failed", data: {sessionID: SESSION, error: {code: "quota_exceeded", data: {reset_at: 4102444800}}}})
    await waitFor(() => tree.calls.result.length === 1)
    assert.equal(tree.calls.result[0].status, "suspended")
    assert.equal(tree.calls.result[0].reset_at, 4102444800)
  } finally {
    runtime.stop()
    tree.server.close()
  }
})

test("board wake is a notification and requires no task result",async () => {
  const tree = await startTree({pending:()=>({task_id:"board-test",attempt:1,stage:1}),result:()=>({})})
  const files = stateFile("http://127.0.0.1:"+tree.port)
  const host = fakeHost()
  const runtime = createRuntime({ctx:host.ctx,options:{stateFile:files.path}})
  try {
    await runtime.start()
    await waitFor(()=>host.prompts.length===1)
    runtime.observe({type:"session.inbox.delivered",data:{sessionID:SESSION,inboxID:host.prompts[0].id}})
    assert.equal((await runtime.claim({sessionID:SESSION})).task.kind,"board_wake")
    for (const path of ['/dispatch-task','/board/schedule','/graph/request']) {
      await assert.rejects(runtime.taskTool(()=>[path,{}],{},{sessionID:SESSION},true),/不能继续派发/)
    }
    runtime.observe({type:"session.idle",data:{sessionID:SESSION}})
    assert.equal(runtime.pendingResult,null)
    assert.equal(tree.calls.result.length,0)
  } finally { runtime.stop();tree.server.close() }
})

test("同一 OpenCode 对话按服务加载 Skill，同 ID 委托回包不串线", async t => {
  let bound = false
  const expected = {task_id:"same", attempt:1, stage:1}
  const host = fakeHost(), events = new EventEmitter(), groups = []
  host.ctx.event.subscribe = async function* ({signal}) {
    for await (const [event] of on(events, "tree", {signal})) yield event
  }
  const root = mkdtempSync(join(tmpdir(), "tree-panel-test-"))
  for (const id of ["dev","release","dev2","release2","release3"]) {
    const tree = await startTree({pending:()=>expected, result:()=>({status:"completed"}),
      topology:id==="dev"?"hybrid":"tree", auth:id, bound:()=>id==="dev"||bound})
    const baseUrl = "http://127.0.0.1:" + tree.port
    const home = id === "release3" ? join(root,"release","data","instances",id) : join(root,id)
    const stateDirectory = join(home,"data","tree-node-opencode")
    mkdirSync(stateDirectory,{recursive:true})
    writeFileSync(join(stateDirectory,"state.json"), JSON.stringify({
      tree:{session_id:id,token:id,base_url:baseUrl}, opencode:{session_id:SESSION,workspace:process.cwd()}
    }))
    groups.push({id, tree, baseUrl, stateDirectory})
    t.after(()=>tree.server.close())
  }
  host.ctx.options = {services:groups.slice(0,4).map(({tree,...s})=>s)}
  const stop = await plugin.setup(host.ctx)
  t.after(stop)
  const call = async (name, args={}) => JSON.parse((await host.tools.get(name).execute(args,{sessionID:SESSION})).content)
  writeFileSync(join(root,"dev","data","panel-instances.json"),JSON.stringify({release3:groups[4].tree.port}))
  await waitFor(()=>host.prompts.length===groups.length,5000)
  assert.equal((await call("tree_load_skill")).tree_service,"dev")
  bound = true
  await assert.rejects(call("tree_load_skill"), /tree_service/)
  const release = await call("tree_load_skill",{tree_service:"release"})
  assert.equal(release.name,"tree-session-collaboration")
  assert.equal(release.native_tools.board_read,undefined)
  assert.equal(release.native_tools.dispatch_task,"tree_dispatch_task")
  assert.equal(release.native_tools.get_collaboration_context,"tree_collaboration_context")
  await assert.rejects(call("tree_board_overview",{tree_service:"release"}), /发行版/)
  await assert.rejects(call("tree_board_overview",{tree_service:"release2"}), /发行版/)
  for(const {id,tree} of groups){
    const wake=host.prompts.find(p=>p.id.startsWith("msg_tree_"+id+"_"))
    events.emit("tree",{type:"session.inbox.delivered",data:{sessionID:SESSION,inboxID:wake.id}})
    await new Promise(resolve=>setImmediate(resolve))
    const claim = await call("tree_claim_task")
    assert.equal(claim.task.skill.tree_service,id)
    await assert.rejects(call("tree_load_skill",{tree_service:id==="dev"?"release":"dev"}), /跨服务/)
    await call("tree_return_task",{status:"completed",content:id})
    assert.deepEqual(tree.calls.result.map(x=>x.content),[id])
    events.emit("tree",{type:"session.idle",data:{sessionID:SESSION}})
    await new Promise(resolve=>setImmediate(resolve))
  }
})

test("mail wake does not submit a result", async () => {
  const tree = await startTree({pending:()=>({task_id:"mail-test",attempt:1,stage:1}),result:()=>({})})
  const files = stateFile("http://127.0.0.1:"+tree.port)
  const host = fakeHost()
  const runtime = createRuntime({ctx:host.ctx,options:{stateFile:files.path}})
  try {
    await runtime.start()
    await waitFor(()=>host.prompts.length===1)
    assert.match(host.prompts[0].text,/消息提醒/)
    runtime.observe({type:"session.inbox.delivered",data:{sessionID:SESSION,inboxID:host.prompts[0].id}})
    assert.equal((await runtime.claim({sessionID:SESSION})).task.kind,"message_wake")
    runtime.observe({type:"session.idle",data:{sessionID:SESSION}})
    assert.equal(runtime.pendingResult,null)
    assert.equal(tree.calls.result.length,0)
  } finally { runtime.stop();tree.server.close() }
})
