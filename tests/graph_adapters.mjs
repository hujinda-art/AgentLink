// Real HTTP adapters against a temporary Python service. Only the native UI callbacks are simulated.
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {createTreePoller} from '../tree_node_dsh/desktop.mjs'
import {createRuntime} from '../tree_node_opencode/plugin/core.mjs'
import {taskTools} from '../agent_harness/tree_task_tools.mjs'

const config = JSON.parse(readFileSync(0, 'utf8'))
const tree = config.topology === 'tree'
const wakeTitle = tree ? /Tree 委托/ : /Graph 协作请求/
const dshQueue = []
const ocQueue = []
const dsh = createTreePoller({
  baseUrl: config.origin, token: config.dshToken, sessionId: 'native-dsh',
  prompt: async input => dshQueue.push(input),
})
const session = {id: 'native-dsh'}
const dshTool = (name, args) => {
  const [, , , prepare, allowed] = taskTools.find(([tool]) => tool === name)
  return dsh.taskTool(prepare, args, allowed)
}
const dshClaim = async () => {
  await dsh.pollOnce()
  const prompt = dshQueue.shift()
  assert.match(prompt.content[0].text, wakeTitle)
  dsh.observe(session, {type: 'user/message', data: {source: {rpcId: prompt.requestId}}})
  return (await dsh.claim()).task
}

const ocTools = new Map()
const oc = createRuntime({
  ctx: {
    location: {directory: process.cwd()},
    tool: {transform: async callback => callback({add: tool => ocTools.set(tool.name, tool)})},
    event: {subscribe: async function* ({signal}) {
      await new Promise(resolve => signal.addEventListener('abort', resolve, {once: true}))
    }},
    session: {
      get: async () => ({id: 'ses_graph_test', location: {directory: process.cwd()}}),
      prompt: async input => {ocQueue.push(input); return {id: input.id, sessionID: input.sessionID}},
      hook: async () => ({}),
    },
  },
  options: {stateFile: config.stateFile},
  timers: {setInterval: () => 0, clearInterval: () => {}},
})
const ocTool = async (name, args) => {
  const result = await ocTools.get(name).execute(args, {sessionID: 'ses_graph_test'})
  return JSON.parse(result.content)
}

try {
  const source = readFileSync(new URL(`../.agents/skills/${config.topology}-session-collaboration/SKILL.md`, import.meta.url), 'utf8')
  const body = source.replace(/\r\n/g, '\n').split('\n---\n').slice(1).join('\n---\n').trim()
  const manual = await dshTool('tree_load_skill', {})
  assert.equal(manual.body, body)
  const original = await dshClaim()
  // Manual loads retain all chapters. Strict claims use the execution excerpt.
  const expected = {...manual}
  if (original.board?.mode === 'strict') {
    assert.ok(body.includes('## 判断断联、恢复与接管'))
    expected.body = body.split('## 判断断联、恢复与接管')[0].trimEnd() +
      '\n\n此为当前回合节选。接管、恢复、改树或未覆盖的操作先用 tree_load_skill 或 load_collaboration_skill 查完整规则。遵守原任务限制，禁止越权。'
  }
  assert.deepEqual(original.skill, expected)
  assert.equal(original.instruction, '先独立核对，再汇总')
  let peerMessage
  if (tree) {
    const {children: [child], topology_revision} = await dshTool(manual.native_tools.get_tree, {})
    const args = {topology_revision, request_id: 'nested', tasks: [
      {child_id: child.child_id, binding_id: child.id, instruction: '核算三乘七'},
    ]}
    const nested = await dshTool(manual.native_tools.delegate_many, args)
    assert.deepEqual(await dshTool(manual.native_tools.delegate_many, args), nested)
    await dshTool(manual.native_tools.send_task_message, {task_id: nested.task_id, kind: 'note', text: '请用中文'})
    peerMessage = () => ocTool(manual.native_tools.send_task_message, {task_id: nested.task_id, kind: 'progress', text: '正在核算'})
  } else {
    const graph = await dshTool('graph_get', {})
    const route = {graph_id: graph.graph_id, revision: graph.revision}
    const peer = graph.peers.find(p => p.label === 'C')
    const args = {...route, request_id: 'nested', tasks: [{peer_id: peer.session_id, instruction: '核算三乘七'}]}
    const nested = await dshTool('graph_request', args)
    assert.equal(original.topic_id, nested.topic_id)
    assert.deepEqual(await dshTool('graph_request', args), nested)
    await dshTool('graph_send', {...route, request_id: 'note', text: '请用中文', peer_id: peer.session_id, topic_id: original.topic_id})
    peerMessage = () => ocTool('graph_send', {...route, peer_id: graph.session_id, request_id: 'answer',
                                              text: '正在核算', topic_id: original.topic_id})
  }
  const waiting = await dshTool('tree_wait_updates', {after: 0, progress: '独立核对完成'})
  assert.equal(waiting.status, 'waiting_subtask')
  dsh.observe(session, {type: 'turn/end'})

  await oc.start()
  if (original.board) {
    const participant = await ocTool('tree_board_overview', {})
    const run_id = original.board.run_id
    assert.equal(participant.run_id, run_id)
    const note = {run_id, scope: 'direct', section: 'exchange', request_id: 'dsh-oc-exchange',
      target_id: participant.session_id, title: '确认版本', body: '本次版本号是多少？'}
    const {entry_id} = await dshTool('tree_board_publish', note)
    assert.equal((await ocTool('tree_board_read', {run_id, entry_id})).body, note.body)
    const {items} = await ocTool('tree_board_search', {run_id, section: 'exchange'})
    assert.ok(items.some(item => item.entry_id === entry_id))
  }
  for (const name of Object.values(manual.native_tools)) assert.ok(ocTools.has(name), name)
  const deadline = Date.now() + 4000
  while (!ocQueue.length && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 10))
  const prompt = ocQueue.shift()
  assert.match(prompt.text, wakeTitle)
  oc.observe({type: 'session.inbox.delivered', data: {sessionID: 'ses_graph_test', inboxID: prompt.id}})
  const {task} = await ocTool('tree_claim_task', {})
  assert.equal(task.topic_id, original.topic_id)
  assert.deepEqual(task.skill, expected)
  assert.deepEqual(await ocTool('tree_load_skill', {}), manual)
  assert.equal(task.instruction, '核算三乘七')
  assert.equal(task.task_updates.updates[0].content.text, '请用中文')
  await peerMessage()
  const resumed = await dshClaim()
  assert.equal(resumed.stage, 2)
  assert.deepEqual(resumed.skill, expected)
  assert.equal(resumed.update_checkpoint, '独立核对完成')
  assert.equal(resumed.task_updates.updates[0].content.text, '正在核算')
  await ocTool('tree_return_task', {status: 'completed', content: '三乘七等于二十一'})
  const updates = await dshTool('tree_read_updates', {after: resumed.task_updates.next_after})
  assert.equal(updates.updates[0].event, 'completed')
  assert.equal(updates.updates[0].content.output, '三乘七等于二十一')
  const returned = await dsh.returnResult({status: 'completed', content: '核对完成，' + updates.updates[0].content.output})
  assert.equal(returned.status, 'completed')
} finally {
  oc.stop()
  dsh.stop()
}
