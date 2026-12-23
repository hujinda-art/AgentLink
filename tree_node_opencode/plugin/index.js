import { readdirSync, mkdirSync, openSync, closeSync, futimesSync } from "node:fs"
import { join, resolve } from "node:path"
import { panelServices } from "../../agent_harness/panel_services.mjs"
import { assertLocalTreeUrl, createRuntime, readStateFile, registerTreeTools, sameDirectory } from "./core.mjs"

async function setupDirectory(ctx, options) {
  const workspace = ctx.location?.directory ?? process.cwd()
  const directory = resolve(ctx.location?.project?.canonical || workspace, options.stateDirectory)
  const runtimes = new Map()
  let hooksInstalled = false
  let scanning = false
  let stopped = false

  async function discover() {
    if (stopped || scanning) return
    scanning = true
    try {
      for (const name of readdirSync(directory)) {
        if (stopped) return
        if (name !== "state.json" && !/^desktop-[a-f0-9]+\.json$/.test(name)) continue
        const stateFile = join(directory, name)
        try {
          const { tree, opencode } = readStateFile(stateFile)
          const id = opencode?.session_id
          if (!id || !tree?.token || !opencode.workspace || !sameDirectory(opencode.workspace, workspace) || runtimes.has(id)) continue
          if (!hooksInstalled) {
            await registerTreeTools(ctx, session => runtimes.get(session))
            await ctx.session.hook("prompt", event => {
              if (options.queueUserMessages !== false && runtimes.has(event.sessionID)) event.delivery = "queue"
            })
            hooksInstalled = true
          }
          if (stopped) return
          const runtime = createRuntime({ ctx, options: { ...options, stateFile }, installTools: false })
          runtimes.set(id, runtime)
          try {
            const stop = await runtime.start()
            if (stopped) stop()
          } catch (error) {
            runtimes.delete(id)
            throw error
          }
        } catch (error) {
          console.warn("[tree-opencode] Could not start session adapter:", error.message)
        }
      }
    } catch (error) {
      if (error.code !== "ENOENT") console.warn("[tree-opencode] Could not read adapter directory:", error.message)
    } finally {
      scanning = false
    }
  }

  await discover()
  const timer = setInterval(() => void discover(), 2000)
  return () => {
    stopped = true
    clearInterval(timer)
    for (const runtime of runtimes.values()) runtime.stop()
  }
}

async function shared(ctx, options) {
  let services = options.services
  const workspace = ctx.location?.directory ?? process.cwd()
  const ports = new Set(), dirs = new Set(), ids = new Set()
  for (const {id, stateDirectory, baseUrl} of services) {
    const port = assertLocalTreeUrl(baseUrl).port || "80"
    const dir = resolve(stateDirectory).toLowerCase()
    if (typeof id !== "string" || !/^(dev|release)[a-z0-9_-]{0,24}$/.test(id) || ids.has(id) || ports.has(port) || dirs.has(dir))
      throw new Error("服务名、端口及目录须独立")
    ids.add(id); ports.add(port); dirs.add(dir)
  }
  const entries = new Map()
  const bySession = session => [...entries.values()].filter(e => e.session === session)
  async function route(session, requested) {
    const all = bySession(session)
    if (!all.length) return
    const active = all.filter(e => e.runtime.turn)
    if (active.length) {
      if (active.length !== 1 || (requested && active[0].id !== requested))
        throw new Error("当前委托已绑定来源服务，禁止跨服务调用")
      return active[0].runtime
    }
    if (requested) return all.find(e => e.id === requested)?.runtime
    if (all.length === 1) return all[0].runtime
    const bound = await Promise.all(all.map(e => e.runtime.bound().catch(() => null)))
    if (bySession(session).some(e => e.runtime.turn)) return route(session, requested)
    if (!bound.includes(null) && bound.filter(Boolean).length === 1) return all[bound.indexOf(true)].runtime
    throw new Error("请指定 tree_service 为已登记的实例名，无法唯一确定绑定服务")
  }
  let stopped = false, scanning = false
  await registerTreeTools(ctx, route, [...ids])
  await ctx.session.hook("prompt", event => {
    if (options.queueUserMessages !== false && bySession(event.sessionID).length) event.delivery = "queue"
  })
  async function discover() {
    if (scanning || stopped) return
    scanning = true
    try {
      const found = new Map(), seen = new Set(), duplicate = new Set()
      services = panelServices(options.services, "opencode")
      for (const {id, stateDirectory, baseUrl} of services) {
        let files
        try { files = readdirSync(stateDirectory) } catch { continue }
        for (const file of files) {
          if (!/^(desktop-[a-f0-9]+|state)\.json$/.test(file)) continue
          const stateFile = join(stateDirectory, file)
          try {
            const {tree, opencode} = readStateFile(stateFile)
            const session = opencode?.session_id
            if (!tree?.token || !session || !opencode.workspace || !sameDirectory(opencode.workspace, workspace)) continue
            if (tree.base_url && assertLocalTreeUrl(tree.base_url).origin !== new URL(baseUrl).origin) continue
            if (tree.runtime_file) {
              const runtimePath = resolve(stateDirectory, "../../runtime.json")
              if (!id.startsWith("release") || resolve(tree.runtime_file) !== runtimePath) continue
              const record = readStateFile(runtimePath)
              if (record.service !== "agentlink" || String(record.port) !== new URL(baseUrl).port) continue
            }
            if (seen.has(tree.token)) duplicate.add(tree.token)
            seen.add(tree.token)
            found.set(id + ":" + session, {id, session, stateFile, baseUrl, token: tree.token})
          } catch { console.warn("[tree-opencode] 无效登记", id) }
        }
      }
      for (const [key, old] of entries) {
        if (found.get(key)?.token === old.token && !duplicate.has(old.token)) continue
        old.runtime.stop()
        entries.delete(key)
      }
      await Promise.all([...found].map(async ([key, entry]) => {
        if (stopped || entries.has(key) || duplicate.has(entry.token)) return
        try {
          const runtime = createRuntime({ctx, installTools:false, options:{...options,
            serviceId: entry.id, stateFile: entry.stateFile, baseUrl: entry.baseUrl}})
          entries.set(key, {...entry, runtime})
          await runtime.start()
          if (stopped) runtime.stop()
        } catch {
          entries.delete(key)
          console.warn("[tree-opencode] 启动失败", entry.id)
        }
      }))
    } finally { scanning = false }
  }
  function pulse() {
    for (const {id, stateDirectory} of services) {
      if (!id.startsWith("release")) continue
      try {
        mkdirSync(stateDirectory, {recursive:true})
        const fd = openSync(join(stateDirectory, ".adapter-active"), "a")
        try { const now = new Date(); futimesSync(fd, now, now) } finally { closeSync(fd) }
      } catch { /* Delivery is independent of the installation status indicator. */ }
    }
  }
  pulse()
  await discover()
  const beat = setInterval(pulse, 5000)
  const timer = setInterval(discover, 2000)
  timer.unref?.()
  beat.unref?.()
  return () => {
    stopped = true
    clearInterval(timer)
    clearInterval(beat)
    for (const e of entries.values()) e.runtime.stop()
    entries.clear()
  }
}

export default {
  id: "tree-opencode-node",
  async setup(ctx) {
    const options = ctx.options || {}
    if (options.services) return shared(ctx, options)
    if (options.stateDirectory) return setupDirectory(ctx, options)
    const runtime = createRuntime({ ctx, options })
    return await runtime.start()
  },
}
