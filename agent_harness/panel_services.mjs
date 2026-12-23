/** Discover panel-created hosts under the two already configured data roots. */
import {readFileSync} from "node:fs"
import {resolve} from "node:path"

export function panelServices(configured, kind) {
  const dev = configured.find(s => s.id === "dev")
  if (!dev) return configured
  let manifest
  try {
    manifest = JSON.parse(readFileSync(resolve(dev.stateDirectory, "../panel-instances.json"), "utf8"))
  } catch {
    return configured
  }
  const result = [...configured]
  for (const [id, port] of Object.entries(manifest ?? {})) {
    const prefix = /^(dev|release)[a-z0-9_-]{1,24}$/.exec(id)?.[1]
    const base = configured.find(s => s.id === prefix)
    if (!prefix || !base || !Number.isInteger(port) || port < 1024 || port > 65535) continue
    const stateDirectory = resolve(base.stateDirectory, "../instances", id, "data", "tree-node-" + kind)
    if (result.some(s => s.id === id || Number(new URL(s.baseUrl).port || 80) === port ||
        resolve(s.stateDirectory).toLowerCase() === stateDirectory.toLowerCase())) continue
    result.push({id, baseUrl: "http://127.0.0.1:" + port, stateDirectory})
  }
  return result
}
