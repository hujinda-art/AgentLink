import assert from 'node:assert/strict'
import test from 'node:test'
import {mkdtempSync, writeFileSync, unlinkSync, rmdirSync} from 'node:fs'
import {tmpdir} from 'node:os'
import {join} from 'node:path'

import {buildPrompt, createTreePoller, requestIdFor} from '../src/agentlink/dsh/desktop.mjs'
import {stateDirectories, taskTools, encodeSessionRequest, hostOrigin} from '../src/agentlink/host/tree_task_tools.mjs'

test('desktop adapters discover only valid local instance directories', () => {
  const base = mkdtempSync(join(tmpdir(), 'fleet-'))
  const file = join(base, 'release-instances.json')
  try {
    for (const key of ['tree-node-opencode','tree-node-dsh']) {
      const primary = join(base, key)
      writeFileSync(file, JSON.stringify({release2: 21000, 'release/../other': 21001, release3: -1}))
      assert.deepEqual(stateDirectories(primary), [primary, join(base, 'instances','release2','data',key)])
    }
  } finally { unlinkSync(file); rmdirSync(base) }
})

test('batch preflight measures encoded bytes before sending', () => {
  const data = {context: '测'.repeat(24000)}
  assert.throws(() => encodeSessionRequest('/sessions/task-message', data), /65536/)
  assert.equal(encodeSessionRequest('/sessions/graph/request', data), JSON.stringify(data))
  assert.throws(() => encodeSessionRequest('/sessions/delegate-many', {context: '测'.repeat(350000)}), /1048576/)
})

test('retry only after an unclaimed native turn ends, twice at most', async () => {
  const {poller, prompts} = fixture()
  for (let i = 0; i < 3; i++) {
    await poller.pollOnce()
    await poller.pollOnce()
    assert.equal(prompts.length, i + 1)
    poller.observe(session, {type: 'user/message', data: {source: {rpcId: prompts[i].requestId}}})
    poller.observe(session, {type: 'turn/end'})
  }
  await poller.pollOnce()
  assert.equal(prompts.length, 3)
  assert.equal(new Set(prompts.map(p => p.requestId)).size, 3)
  poller.stop()
})

const expected = {task_id: 'abc123', attempt: 1, stage: 2}
const session = {id: 'session-1'}
const task = {...expected, instruction: '只读检查 README'}

function fixture(topology = 'tree', autoRetry = false, notice = false) {
  const calls = []
  const prompts = []
  const results = ['buffered', 'completed']
  const poller = createTreePoller({
    baseUrl: 'http://127.0.0.1:8000', token: 'fixture', sessionId: session.id,
    async fetchImpl(url, init) {
      const path = new URL(url).pathname
      calls.push({path, auth: init.headers.Authorization, payload: JSON.parse(init.body)})
      const skill = {name: topology + '-session-collaboration', body: '共享规则'}
      const reply = {
        '/sessions/dsh-desktop/pending': {expected: notice ? {...expected,task_id:'mail-test'} : expected, topology}, '/sessions/presence': {},
        '/sessions/graph/describe': {graph_id: 'abc', revision: 1},
        '/sessions/graph/request': {status: 'queued'},
        '/sessions/graph/send': {status: 'queued'},
        '/sessions/load-skill': skill,
        '/sessions/claim': {task: {...(notice ? {kind:'message_wake'} : task), skill: JSON.parse(init.body).include_skill ? skill : undefined}},
        '/sessions/extension-request': {status: 'extension_requested'},
        '/sessions/task-message': {status: 'queued'},
        '/sessions/wait-updates': {status: 'waiting_subtask'},
      }[path] ?? {status: results.shift(), ...(autoRetry ? {auto_retry: true} : {})}
      return {ok: true, json: async () => reply}
    },
    async prompt(request) { prompts.push(request); return {accepted: true} },
  })
  return {calls, prompts, poller}
}

test('唤醒提示只包含稳定任务阶段 ID，任务正文由领取接口提供', () => {
  assert.equal(requestIdFor(expected), 'tree:abc123:1:2')
  assert.match(buildPrompt(task), /task_id=abc123 attempt=1 stage=2/)
  assert.doesNotMatch(buildPrompt(task), /README/)
})

test('Hybrid 唤醒和原生工具映射', async () => {
  const {poller, prompts} = fixture('hybrid')
  await poller.pollOnce()
  assert.match(JSON.stringify(prompts), /Hybrid 协作请求/)
  poller.observe(session, {type: 'user/message', data: {source: {rpcId: requestIdFor(expected)}}})
  const {task} = await poller.claim()
  assert.equal(task.skill.name, 'hybrid-session-collaboration')
  assert.equal(task.skill.native_tools.request_collaboration, 'graph_request')
  poller.stop()
})

test('Tree 用户主动委托无上游，领取后自动关联本阶段', async () => {
  const {poller, calls} = fixture()
  const invoke = (name, args = {}) => {
    const [, , , prepare, allowed] = taskTools.find(([tool]) => tool === name)
    return poller.taskTool(prepare, args, allowed)
  }
  const skill = await invoke('tree_load_skill')
  assert.equal(skill.native_tools.configure_tree, 'tree_configure')
  await invoke('tree_list_children')
  assert.equal(calls.at(-1).path, '/sessions/task-children')
  const args = {request_id: 'u', topology_revision: 1, tasks: [{child_id: 'c', binding_id: 'b', instruction: '检查'}]}
  await invoke('tree_delegate_many', args)
  assert.equal(calls.at(-1).path, '/sessions/delegate')
  assert.equal(calls.at(-1).payload.background, false)
  assert.ok(!('upstream' in calls.at(-1).payload))
  await poller.pollOnce()
  poller.observe(session, {type: 'user/message', data: {source: {rpcId: requestIdFor(expected)}}})
  await assert.rejects(invoke('tree_delegate_many', args))
  await poller.claim()
  await invoke('tree_delegate_many', {...args, request_id: 'nested'})
  assert.deepEqual(calls.at(-1).payload.upstream, expected)
  assert.equal(calls.at(-1).payload.background, true)
  poller.stop()
})

test('Graph 普通回合可主动请求，自动回合复用原阶段并在等待后交还控制', async () => {
  const {poller, calls, prompts} = fixture('graph')
  const invoke = (name, args) => {
    const [, , , prepare, allowed] = taskTools.find(([tool]) => tool === name)
    return poller.taskTool(prepare, args, allowed)
  }
  const loaded = await invoke('tree_load_skill', {})
  assert.equal(loaded.native_tools.request_collaboration, 'graph_request')
  const route = await invoke('graph_get', {})
  const args = {...route, tasks: [{peer_id: 'peer-1', instruction: '校对中文'}], request_id: 'r1'}
  await invoke('graph_request', args)
  assert.deepEqual(calls.at(-1).payload, args)
  await poller.pollOnce()
  assert.match(prompts[0].content[0].text, /Graph 协作请求/)
  assert.doesNotMatch(prompts[0].content[0].text, /README/)
  poller.observe(session, {type: 'user/message', data: {source: {rpcId: requestIdFor(expected)}}})
  assert.deepEqual((await poller.claim()).task.skill, loaded)
  await invoke('graph_request', {...args, request_id: 'r2'})
  assert.deepEqual(calls.at(-1).payload, {...args, request_id: 'r2', upstream: expected})
  await invoke('graph_broadcast', {...route, text: '补充', request_id: 'r3'})
  assert.equal(calls.at(-1).payload.broadcast, true)
  await invoke('tree_wait_updates', {after: 0, progress: '完成复核'})
  assert.deepEqual(calls.at(-1).payload.upstream, expected)
  poller.observe(session, {type: 'turn/end'})
  await poller.pollOnce()
  assert.equal(calls.some(call => call.path === '/sessions/result'), false)
})

test('桌面队列受理时不领取，并对同一阶段只投递一次', async () => {
  const {poller, calls, prompts} = fixture()
  await poller.pollOnce()
  await poller.pollOnce()
  assert.deepEqual(calls[0], {path: '/sessions/dsh-desktop/pending', auth: 'Bearer fixture',
                             payload: {native_session_id: session.id}})
  assert.equal(prompts.length, 1)
  assert.equal(prompts[0].mode, 'queue')
  assert.equal(prompts[0].sessionId, session.id)
  assert.equal(prompts[0].requestId, requestIdFor(expected))
  assert.deepEqual(await poller.claim(), {task: null})
  assert.equal(calls.filter(x => x.path === '/sessions/claim').length, 0)
})

test('收到宿主接管回执后不再重传', async () => {
  const {poller, calls} = fixture('tree', true)
  await poller.pollOnce()
  poller.observe(session, {type: 'user/message', data: {source: {rpcId: requestIdFor(expected)}}})
  await poller.claim()
  assert.equal((await poller.returnResult({status: 'completed', content: 'done'})).auto_retry, true)
  poller.observe(session, {type: 'turn/end'})
  await poller.pollOnce()
  assert.equal(calls.filter(x => x.path === '/sessions/result').length, 1)
  poller.stop()
})

test('只有匹配的原生回合可以领取和回传，暂存结果可重送', async () => {
  const {poller, calls} = fixture()
  await poller.pollOnce()
  const event = {type: 'user/message', data: {source: {rpcId: requestIdFor(expected)}}}
  poller.observe({id: 'session-other'}, event)
  assert.equal(poller.inTreeTurn, false)
  poller.observe(session, event)
  assert.equal(poller.inTreeTurn, true)
  const claimed = await poller.claim()
  assert.equal(claimed.task.skill.native_tools.delegate, 'tree_delegate_many')
  assert.equal(claimed.task.skill.body, '共享规则')
  assert.equal(claimed.task.instruction, task.instruction)
  assert.deepEqual(await poller.claim(), claimed)
  assert.deepEqual(calls.at(-1).payload, {expected, include_skill: true})
  assert.deepEqual(await poller.returnResult({status: 'completed', content: 'done'}), {status: 'buffered'})
  poller.observe(session, {type: 'turn/end'})
  assert.equal(poller.inTreeTurn, false)
  await poller.pollOnce()
  const results = calls.filter(x => x.path === '/sessions/result')
  assert.equal(results.length, 2)
  assert.deepEqual(results[0].payload, {...expected, status: 'completed', content: 'done'})
  assert.deepEqual(results[1].payload, results[0].payload)
})

test('任务回合失败退出时通知 Tree', async () => {
  const {poller, calls} = fixture()
  await poller.pollOnce()
  poller.observe(session, {type: 'user/message', data: {source: {rpcId: requestIdFor(expected)}}})
  await poller.claim()
  poller.observe(session, {type: 'turn/end'})
  await poller.pollOnce()
  assert.equal(calls.find(x => x.path === '/sessions/result').payload.status, 'failed')
})

test('申请加时会交回当前阶段，结束回合时保留审批状态', async () => {
  const {poller, calls} = fixture()
  await poller.pollOnce()
  poller.observe(session, {type: 'user/message', data: {source: {rpcId: requestIdFor(expected)}}})
  await poller.claim()
  const details = {requested_seconds: 180, reason: '资料尚未核对完', progress: '已找到两份附件'}
  assert.equal((await poller.requestExtension(details)).status, 'extension_requested')
  assert.deepEqual(calls.at(-1).payload, {...expected, ...details})
  poller.observe(session, {type: 'turn/end'})
  await poller.pollOnce()
  assert.equal(calls.some(call => call.path === '/sessions/result'), false)
})

test('普通会话可以排入消息，Tree 回合等待更新后不会误报失败', async () => {
  const {poller, calls} = fixture()
  const [, , , send, allowUserTurn] = taskTools.find(([name]) => name === 'tree_send_message')
  const [, , , wait] = taskTools.find(([name]) => name === 'tree_wait_updates')
  assert.equal((await poller.taskTool(send, {
    task_id: expected.task_id, kind: 'question', text: '用哪个版本？',
  }, allowUserTurn)).status, 'queued')
  await poller.pollOnce()
  poller.observe(session, {type: 'user/message', data: {source: {rpcId: requestIdFor(expected)}}})
  await poller.claim()
  const checkpoint = {after: 3, progress: '已完成独立检查'}
  assert.equal((await poller.taskTool(wait, checkpoint)).status, 'waiting_subtask')
  assert.deepEqual(calls.at(-1).payload, {upstream: expected, ...checkpoint})
  poller.observe(session, {type: 'turn/end'})
  await poller.pollOnce()
  assert.equal(calls.some(call => call.path === '/sessions/result'), false)
})

test('明确额度错误上报暂停而非普通失败', async () => {
  const {poller, prompts, calls} = fixture('tree', true)
  await poller.pollOnce()
  poller.observe(session, {type: 'user/message', data: {source: {rpcId: prompts[0].requestId}}})
  await poller.claim()
  poller.observe(session, {type: 'turn/end', data: {error: {code: 'insufficient_quota', resetsAt: 4102444800000}}})
  await poller.pollOnce()
  assert.equal(calls.find(c => c.path === '/sessions/result').payload.status, 'suspended')
  assert.equal(calls.find(c => c.path === '/sessions/result').payload.reset_at, 4102444800)
  poller.stop()
})

test('managed plugins follow port changes and reject invalid host records', () => {
  const folder = mkdtempSync(join(tmpdir(), 'agentlink-host-'))
  const path = join(folder, 'runtime.json')
  try {
    assert.equal(hostOrigin(undefined, 'manual'), 'manual')
    for (const port of [18765, 30001]) {
      writeFileSync(path, JSON.stringify({service: 'agentlink', port}))
      assert.equal(hostOrigin(path), 'http://127.0.0.1:' + port)
    }
    writeFileSync(path, JSON.stringify({service: 'agentlink', port: -1}))
    assert.throws(() => hostOrigin(path))
  } finally {
    unlinkSync(path)
    rmdirSync(folder)
  }
})

test('mail wake reads inbox without returning a result', async () => {
  const {poller,calls,prompts} = fixture('hybrid',false,'mail')
  try {
    await poller.pollOnce()
    assert.match(JSON.stringify(prompts), /消息提醒/)
    poller.observe(session,{type:'user/message',data:{source:{rpcId:prompts[0].requestId}}})
    assert.equal((await poller.claim()).task.kind,'message_wake')
    const [,,,prepare,allow] = taskTools.find(item=>item[0]==='graph_messages')
    await poller.taskTool(prepare,{after:0},allow)
    poller.observe(session,{type:'turn/end'})
    await poller.pollOnce()
    assert.ok(calls.some(x=>x.path==='/sessions/graph/messages'))
    assert.ok(!calls.some(x=>x.path==='/sessions/result'))
  } finally {poller.stop()}
})
