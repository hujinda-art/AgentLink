import { adapterPulse, stateDirectories } from "../../host/tree_task_tools.mjs"
import { readdirSync } from "node:fs"
import { join, resolve } from "node:path"
import { createRuntime, readStateFile, registerTreeTools, sameDirectory } from "./core.mjs"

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
      for (const dir of stateDirectories(directory)) {
      let files
      try { files = readdirSync(dir) } catch { continue }
      for (const name of files) {
        if (stopped) return
        if (name !== "state.json" && !/^desktop-[a-f0-9]+\.json$/.test(name)) continue
        const stateFile = join(dir, name)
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
      }
    } catch (error) {
      if (error.code !== "ENOENT") console.warn("[tree-opencode] Could not read adapter directory:", error.message)
    } finally {
      scanning = false
    }
  }

  await discover()
  const stopPulse = adapterPulse(directory)
  const timer = setInterval(() => void discover(), 2000)
  return () => {
    stopPulse()
    stopped = true
    clearInterval(timer)
    for (const runtime of runtimes.values()) runtime.stop()
  }
}

export default {
  id: "tree-opencode-node",
  async setup(ctx) {
    const options = ctx.options || {}
    if (options.stateDirectory) return setupDirectory(ctx, options)
    const runtime = createRuntime({ ctx, options })
    return await runtime.start()
  },
}
