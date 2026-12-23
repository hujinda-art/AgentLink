import test from 'node:test'
import assert from 'node:assert/strict'
import {createServer} from 'node:http'
import {existsSync, mkdtempSync, mkdirSync, rmSync, writeFileSync} from 'node:fs'
import {tmpdir} from 'node:os'
import {join} from 'node:path'
import {setTimeout as delay} from 'node:timers/promises'
import {apply} from '../desktop.mjs'

test('重叠的端口或目录在启动前被拒绝', () => {
  const dev = {id:'dev', baseUrl:'http://127.0.0.1:8765', stateDirectory:'dev'}
  for (const other of [{stateDirectory:'b'}, {baseUrl:'http://localhost:18765'}]) {
    assert.throws(() => apply({}, {services:[dev, {...dev, id:'release', ...other}]}), /独立/)
  }
})

test('四个固定服务和运行中新建的网页进程可在同一原会话独立心跳并原路回复', async t => {
  const root = mkdtempSync(join(tmpdir(), 'tree-dual-'))
  const servers = [], services = [], calls = [], prompts = [], tools = new Map()
  let observe, stop
  t.after(() => {
    stop?.()
    servers.forEach(server => {server.close(); server.closeAllConnections()})
    rmSync(root, {recursive:true, force:true})
  })
  const agent = {id:'same-native'}
  for (const id of ['dev','release','dev2','release2','dev3']) {
    const server = createServer(async (req, res) => {
      let raw = ''
      req.setEncoding('utf8')
      for await (const chunk of req) raw += chunk
      const body = JSON.parse(raw)
      calls.push({id, path:req.url, auth:req.headers.authorization, body})
      const skill = {name:'tree-session-collaboration',body:id}
      const reply = {
        '/sessions/dsh-desktop/pending': {expected:{task_id:'same',stage:1,attempt:1}},
        '/sessions/claim': {task:{skill, instruction:id}},
        '/sessions/load-skill': skill,
      }[req.url] || {status:'completed'}
      res.end(JSON.stringify(reply))
    })
    servers.push(server)
    await new Promise(ok => server.listen(0,'127.0.0.1',ok))
    const baseUrl = 'http://127.0.0.1:' + server.address().port
    const home = id === 'dev3' ? join(root,'dev','data','instances',id) : join(root,id)
    const stateDirectory = join(home,'data','tree-node-dsh')
    mkdirSync(stateDirectory,{recursive:true})
    const tree = {token:'mock-'+id}
    if (id.startsWith('release')) {
      tree.base_url = baseUrl
      tree.runtime_file = join(root,id,'runtime.json')
      writeFileSync(tree.runtime_file, JSON.stringify({service:'agentlink',port:server.address().port}))
    }
    writeFileSync(join(stateDirectory,'desktop-abc.json'),JSON.stringify({
      tree, dsh:{session_id:agent.id,require_existing_session:true,desktop_native:true}
    }))
    services.push({id,stateDirectory,baseUrl})
  }
  apply({
    sessionController:{async prompt(msg){prompts.push(msg)}},
    tools:{register(tool){assert.ok(!tools.has(tool.name));tools.set(tool.name,tool)}},
    on(_,fn){observe=fn}, effect(fn){stop=fn()},
  },{services:services.slice(0,4),pollIntervalMs:50})
  writeFileSync(join(root,'dev','data','panel-instances.json'),JSON.stringify({dev3:servers[4].address().port}))
  for(let i=0; i<250 && prompts.length<services.length; i++) await delay(20)
  assert.ok(existsSync(join(services[1].stateDirectory,'.adapter-active')))
  assert.equal(prompts.length,services.length)
  assert.notEqual(prompts[0].requestId,prompts[1].requestId)
  const invoke = async (name,args={}) => JSON.parse(await tools.get(name).execute(args,{agent}))
  await assert.rejects(invoke('tree_load_skill'),/tree_service/)
  for (const {id} of services) {
    assert.ok(calls.some(x => x.id===id && x.path==='/sessions/presence' && x.body.active))
    assert.equal((await invoke('tree_load_skill',{tree_service:id})).body,id)
    const request = prompts.find(x=>x.requestId.startsWith(id+':'))
    observe(agent,{type:'user/message',data:{source:{rpcId:request.requestId}}})
    assert.equal((await invoke('tree_claim_task')).task.instruction,id)
    await assert.rejects(invoke('tree_load_skill',{tree_service:id==='dev'?'release':'dev'}),/跨服务/)
    await invoke('tree_return_task',{status:'completed',content:'回复-'+id})
    observe(agent,{type:'turn/end',data:{}})
    assert.deepEqual(calls.filter(x=>x.id===id && x.path==='/sessions/result').map(x=>x.body.content),['回复-'+id])
  }
  for(const x of calls) {
    assert.equal(x.auth,'Bearer mock-'+x.id)
    assert.ok(!('tree_service' in x.body))
  }
})
