"""Run with python -m experiments.topology_lab.runner OUTPUT_DIRECTORY."""
import random
import sys
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path
from time import perf_counter

from experiments.communication_lab.common import Trace, encode
from .cases import LINKS, NODES, CHANGE, dataset, grade, vector
from .wire import channels
import json,urllib.request
from agent_harness.config import load_env
from agent_harness.model import Model
load_env()
m=Model()
def query(prompt,timeout):
    body=dict(model=m.model,messages=[dict(role="user",content=prompt)],temperature=0,max_tokens=1200,thinking={"type":"disabled"},response_format={"type":"json_object"})
    req=urllib.request.Request(m.base_url+"/chat/completions",json.dumps(body).encode(),{"Content-Type":"application/json","Authorization":"Bearer "+m.key})
    with urllib.request.urlopen(req,timeout=timeout) as response:
        reply=json.load(response)
    return reply['choices'][0]['message']['content'],reply.get("usage",{}).get("total_tokens")


LIMIT = 24
SECONDS = 120


def intro(node,top,exp):
    edges = LINKS[top]
    peers = edges if top=='graph' else ['DE'] if top=='hybrid' else []
    tree = [e for e in edges if e not in peers]
    neighbors = [e.replace(node,'') for e in edges if node in e]
    problem,data = dataset(exp)
    return (f'你是{node}。全队任务：{problem}\n你掌握的数据：{encode(data[node])}\n'
            f'上下级边(前者是上级){tree}，平级边{peers}。你仅能发给{neighbors}，所有边均可双向传信息，分工可交给下级或平级。'
            'A负责启动和最终提交。自主决定如何分工、计算和汇总。主动转达非邻居所需信息，尽快准确交付。'
            '只输出JSON对象。可用字段：send为对象，键为单个邻居字母，值为消息，可一次发多人；'
            'work为本人计算的仓库结果(仅审计题)；draft为初版对象(仅变更题的A)；final为交付对象(仅A)。'
            '自己输出的内容只有send会传给别人。等回复时输出{}，收到新消息才会再次行动。不要发客套或重复确认。'
            '初版与修订版分开提交。全队最多24次行动。以下是你的历史和新消息：\n')


def invoke(prompt,timeout):
    start=perf_counter()
    try:
        raw,tokens=query(prompt,timeout)
    except Exception as exc:
        return perf_counter()-start,{},0,type(exc).__name__
    return perf_counter()-start,raw,tokens,None


def run(exp,top,log,deliver):
    inputs={n:intro(n,top,exp) for n in NODES}
    log('inputs',model=m.model,prompts=inputs)
    inbox={n:[] for n in NODES}
    inbox['A'].append(['用户','开始'])
    history={n:[] for n in NODES}
    busy=dict.fromkeys(NODES,0.)
    calls=dict.fromkeys(NODES,0)
    pending={}
    final=draft=None
    reminded=False
    messages=tokens=errors=0
    start=perf_counter()
    with ThreadPoolExecutor(5) as pool:
        while True:
            left=SECONDS-(perf_counter()-start)
            if final is not None or left<=0:
                break
            for n in NODES:
                if not inbox[n] or n in pending.values() or sum(calls.values())>=LIMIT:
                    continue
                batch,inbox[n]=inbox[n],[]
                history[n].append(dict(received=batch))
                calls[n]+=1
                log('start',node=n,batch=batch)
                pending[pool.submit(invoke,inputs[n]+encode(history[n]),min(left,50))]=n
            if not pending:
                if reminded or sum(calls.values())>=LIMIT:
                    break
                reminded=True
                inbox['A'].append(['系统','全队已停止行动，检查是否还缺信息，及时交付。'])
                continue
            done,_=wait(pending,timeout=left,return_when=FIRST_COMPLETED)
            for future in done:
                if perf_counter()-start>=SECONDS or final is not None:
                    break
                n=pending.pop(future)
                duration,raw,count,error=future.result()
                busy[n]+=duration
                tokens+=count or 0
                try:
                    action=json.loads(raw)
                    if not isinstance(action,dict):
                        raise ValueError
                except (ValueError,TypeError):
                    error=error or 'format'
                    action={}
                log('action',node=n,raw=raw,seconds=duration,tokens=count,error=error)
                history[n].append(dict(self=action))
                if error:
                    errors+=1
                    inbox[n].append(['系统','未取得合法JSON动作，请重试'])
                    continue
                outgoing=action.get('send',{})
                for v,msg in (outgoing.items() if isinstance(outgoing,dict) else []):
                    text=msg if isinstance(msg,str) else encode(msg)
                    if (n+v not in LINKS[top] and v+n not in LINKS[top]) or not text.strip() or len(text)>8000:
                        log('reject',node=n,target=v)
                        inbox[n].append(['系统',f'给{v}发送失败，检查邻居和内容'])
                        continue
                    inbox[v].append([n,deliver(n,v,text)])
                    messages+=1
                if n!='A':
                    continue
                if exp==26 and draft is None:
                    candidate=action.get('draft')
                    if isinstance(candidate,dict) and vector(candidate.get('plan'),3):
                        draft=candidate
                        log('change',node='D',text=CHANGE)
                        inbox['D'].append(['供应商',CHANGE])
                        inbox['A'].append(['系统','已收初版，变更已发给D，请等待变更内容。'])
                    elif 'final' in action or 'draft' in action:
                        inbox[n].append(['系统','请先交draft，plan为三项非负整数数组'])
                elif isinstance(action.get('final'),dict):
                    final=action['final']
        elapsed=perf_counter()-start
        log('stop',elapsed=elapsed)
        for future,n in pending.items():
            duration,raw,count,error=future.result()
            tokens+=count or 0
            busy[n]+=max(0,duration-(perf_counter()-start-elapsed))
            log('late',node=n,raw=raw,seconds=duration,tokens=count,error=error)
    points=grade(exp,final,draft)
    loads=list(busy.values())
    result=dict(exp=exp,top=top,seconds=round(elapsed,3),submitted=final is not None,
                calls=calls,busy={n:round(t,3) for n,t in busy.items()},
                jain=round(sum(loads)**2/(5*sum(t*t for t in loads)),3),
                messages=messages,tokens=tokens,errors=errors,reminded=reminded,
                draft=draft,final=final,points=points,score=sum(points.values()))
    log('result',**result)
    return result


if __name__=='__main__':
    out=Path(sys.argv[1])
    out.mkdir(parents=True,exist_ok=True)
    pairs=[(exp,top) for exp in (24,25,26) for top in LINKS]
    random.Random(242526).shuffle(pairs)
    for exp,top in pairs:
        path=out/f'{exp}-{top}.jsonl'
        if path.exists():
            if any(json.loads(s)['event']=='result' for s in path.read_text(encoding='utf8').splitlines()):
                continue
            raise RuntimeError(f'Preserve incomplete log before rerunning: {path}')
        print('start',exp,top,flush=True)
        with path.open('x',encoding='utf8',buffering=1) as stream:
            log=Trace(stream)
            with channels(top,log) as deliver:
                r=run(exp,top,log,deliver)
                print(r['score'],r['seconds'],r['messages'],r['errors'],flush=True)
