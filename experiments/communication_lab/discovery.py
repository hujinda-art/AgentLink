"""Seven-node paired evidence experiment. Synthetic records only, isolated sessions per arm."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import random
from time import monotonic, perf_counter
from urllib.request import Request, urlopen

from agent_harness.config import load_env
from agent_harness.model import Model
from agent_sessions.pipeline import RequestWindow
from .common import Lab, check, encode
from .information_gap import LINKS

ROLES=dict(A="总调度",B="物资主管",C="运输主管",D="库存",E="采购",F="路线",G="运力")
TEAM={"A":"BC","B":"DE","C":"FG"}
TOPICS=["冷藏复验","渡口豁免","雨季补贴","红标放行","陶箱回收","夜间加签"]
FIELDS=["账面存量","冻结量","到货量","路线趟数","每车箱数","最低需求"]
RULE="只用指定批次本区记录。实际执行令优先于部门通知，部门通知优先于快报。同级取最新已生效版本。忽略草案、撤销、旧批次和外区记录。"
SLOTS={"A":["专项额度"],"B":["账面存量","冻结量","到货量","每车箱数","路线趟数"],
       "C":["最低需求","每车箱数","路线趟数"],"D":["最低需求","每车箱数","路线趟数"]}
GOAL={"A":"查明该专项本区最终可放行多少箱。专项可由非主管部门代管。",
      "B":"当班最多能送多少箱？库存减冻结再加已到货，与运输上限取小。",
      "C":"多份通知口径不一，按有效文件判断最低需求未满足的箱数。",
      "D":"核算当班未满足的最低需求箱数，出现新文件时须重新核实。"}
def calculate(family,values):
    if family=="A":
        return values[0]
    if family=="B":
        stock,frozen,incoming,cap,trips=values
        return min(stock-frozen+incoming,cap*trips)
    need,cap,trips=values
    return max(0,need-cap*trips)


def dataset(count=6):
    out=[]
    for i in range(count):
        for family in "ABCD":
            rng=random.Random(922+i*4+"ABCD".index(family))
            ident=family+str(i+1).zfill(2)
            topic=TOPICS[i%6]
            who="DEFGBC"[i%6]
            docs={a:[] for a in ROLES}
            numbers=iter(rng.sample(range(101,999),500))
            base=f"云海城{topic}，北区第{301+i}批。"
            question=base+GOAL[family]+RULE+"按顺序核对以下字段："+encode(SLOTS[family])
            def doc(actor,name,value,status="执行令 v2 生效",where="本区本批"):
                row=[next(numbers),f"{where} {topic} {name} {status}",value]
                docs[actor].append(row)
                return row
            values=[rng.randrange(180,380),rng.randrange(20,70),rng.randrange(30,90),
                    rng.randrange(23,42),rng.randrange(3,7),rng.randrange(290,450)]
            owners=dict(zip(FIELDS,"DDEFGB"))
            valid={}
            for n,value in zip(FIELDS,values):
                a=owners[n]
                valid[n]=doc(a,n,value)
                doc(a,n,value+11,"快报 v9 生效")
                doc(a,n,value+9,"执行令 v3 草案")
                doc(a,n,value+5,"执行令 v4 生效","南区本批")
            if family=="A":
                valid["专项额度"]=doc(who,"专项额度",rng.randrange(60,170))
                for actor in "BCDEFG":
                    doc(actor,"专项额度",rng.randrange(80,190),"部门通知 v5 生效")
                    doc(actor,"专项额度",rng.randrange(90,200),"执行令 v4 已撤销")
            if family in "CD":
                name=SLOTS[family][i%3]
                valid[name]=doc("CEDBFE"[i%6],name,valid[name][2]+8,"执行令 v3 生效")
            for actor,files in docs.items():
                for _ in range(14):
                    doc(actor,rng.choice(FIELDS+["专项额度"]),rng.randrange(10,290),
                        rng.choice(["执行令 v8 生效","部门通知 v6 生效"]),rng.choice(["本区上批","南区本批","北区下批"]))
                rng.shuffle(files)
            truth=[valid[k][0] for k in SLOTS[family]]
            initial=truth.copy()
            extra={}
            if family=="D":
                name=SLOTS[family][i%3]
                actor="FGECBD"[i%6]
                extra[actor]=[[next(numbers),f"本区本批 {topic} {name} 执行令 v5 生效",valid[name][2]+3],
                              [next(numbers),f"本区本批 {topic} {name} 执行令 v6 草案",valid[name][2]+9]]
                truth[i%3]=extra[actor][0][0]
            tags={a:[role] for a,role in ROLES.items()}
            tags[who].append(topic)
            if family=="D":
                tags[actor].append("最新补令")
            out.append(dict(id=ident,question=question,docs=docs,extra=extra,tags=tags,
                            initial=initial,truth=truth,order=rng.sample(["tree","strict"],2)))
    return out


def ask(model,gate,system,data,deadline):
    payload={"model":model.model,"temperature":0,"max_tokens":200,"thinking":{"type":"disabled"},
             "response_format":{"type":"json_object"},"messages":[{"role":"system","content":system},
             {"role":"user","content":encode(data)}]}
    req=Request(model.base_url+"/chat/completions",data=encode(payload).encode(),
                headers={"Authorization":"Bearer "+model.key,"Content-Type":"application/json"})
    def send(seconds):
        with urlopen(req,timeout=min(40,seconds)) as resp:
            return json.load(resp)
    result=gate.call(send,deadline=deadline)
    raw=result["choices"][0]["message"]["content"]
    try:
        obj=json.loads(raw)
    except ValueError:
        obj={}
    return obj if isinstance(obj,dict) else {},raw,result.get("usage",{}).get("total_tokens",0)


def pick(vals,options,limit):
    if not isinstance(vals,list):
        return []
    return list(dict.fromkeys(x for x in vals if type(x) in (int,str) and x in options))[:limit]


class Trial:
    def __init__(self,lab,case,arm,model,gate):
        self.lab,self.case,self.arm,self.model,self.gate=lab,case,arm,model,gate
        self.strict=arm=="strict"
        self.t,self.ids,self.h=lab.t,lab.ids,lab.host
        self.events=[]
        self.seq=0
        self.start=perf_counter()
        self.deadline=monotonic()+150
        self.docs={k:list(v) for k,v in case["docs"].items()}

    def board(self,actor,op,**kw):
        self.seq+=1
        if op in ("publish","request-help","respond-help"):
            kw["request_id"]=str(self.seq)
        start=perf_counter()
        obj=self.h.board.agent(self.t[actor],op,dict(run_id=self.run,**kw))
        self.events.append(dict(op=op,node=actor,ms=round((perf_counter()-start)*1000,3)))
        return obj

    def setup(self):
        self.h.create_tree(self.t["A"],[self.t[k] for k in "BCDEFG"],"star")
        links=[dict(parent_id=self.ids[a],child_id=self.ids[b]) for a,b in LINKS]
        tree=self.h.configure_tree(self.t["A"],"custom",[],links,1)
        if self.strict:
            key=(self.ids["A"],tree["revision"])
            policy=self.h.board.operator(*key,"open",admin_id=self.ids["A"])
            self.run=policy["run_id"]
            cfg=self.h.board.operator(*key,"options",self.run,help=True,moderation=False,routing=False,
                                      policy_revision=policy["policy_revision"])
            region=self.h.board.operator(*key,"create-region",self.run,name="北区调度",members=list(self.ids.values()),
                                         deciders=[],policy_revision=cfg["policy_revision"])
            self.area=region["regions"][0]["region_id"]
            for a,tags in self.case["tags"].items():
                self.board(a,"declare",capabilities=tags)

    def call(self,a,action,rule,**data):
        self.calls+=1
        check(self.calls<=12,"phase inference budget")
        system=f"你是{a} {ROLES[a]}。依据业务规则行动。记录格式为[编号,说明,数值]。只返回JSON对象。"+rule
        start=perf_counter()
        ans,raw,tokens=ask(self.model,self.gate,system,data,self.deadline)
        self.events.append(dict(node=a,op=action,ms=round((perf_counter()-start)*1000,2),
                                system=system,input=data,output=raw,tokens=tokens))
        return ans

    def consult(self,tag,question):
        q=self.board("A","request-help",section="question",tags=[tag],title=tag,body=question)["entry_id"]
        records=[]
        for a in "BCDEFG":
            with self.h._transaction() as (db,_):
                key=self.h.board.pending_wake(db,self.ids[a])
            if not key:
                continue
            notices=self.h.claim(self.t[a],expected=key)["notifications"]
            if not any(x["ref"]==q for x in notices):
                continue
            post=self.board(a,"read",entry_id=q)
            ans=self.call(a,"respond","挑选至多三条与问题相关的有效依据。返回 {\"ids\":[编号]}，没有则空数组。",
                          question=post["body"],local=self.docs[a])
            rows=self.select(ans,self.docs[a],3)
            if rows:
                self.board(a,"respond-help",action="answer",entry_id=q,answer=encode(rows))
                records=json.loads(self.board("A","read",entry_id=q)["answer"])
                break
            self.board(a,"respond-help",action="insufficient",entry_id=q)
        self.board("A","close-help",entry_id=q)
        return records

    @staticmethod
    def select(ans,available,n):
        refs={r[0]:r for r in available}
        return [refs[x] for x in pick(ans.get("ids"),refs,n)]

    def branch(self,parent,a,job):
        work=self.lab.claim(a,job)
        question=work["instruction"]
        children=TEAM.get(a,"")
        rule='从本地挑选最多五条有效证据，返回 {"ids":[数字编号]}。没有就用空数组。'
        if children:
            rule+='同时决定向哪些直属下级查证，JSON增加 children 字母数组，可选全部。子节点职责'+encode({k:ROLES[k] for k in children})
        if self.strict:
            rule+='可选将有跨组复核价值的所选证据发布到本区域，需发布则增加 publish:true。'
        ans=self.call(a,"select",rule,question=question,local=self.docs[a])
        rows=self.select(ans,self.docs[a],5)
        if rows and self.strict and ans.get("publish") is True:
            self.board(a,"publish",scope="region",target_id=self.area,section="knowledge",
                       title=self.phase+" 核验",body=encode(rows))
        targets=pick(ans.get("children"),list(children),2)
        if targets:
            jobs=self.lab.dispatch(a,{k:question for k in targets},upstream=work)
            for k,t in jobs.items():
                rows+=self.branch(a,k,t)
        if children and rows:
            summary=self.call(a,"review",'选择需要转给上级的依据，去掉无关或被取代的版本，最多五条。返回 {"ids":[数字编号]}。',
                              question=question,records=rows)
            rows=self.select(summary,rows,5)
        self.lab.finish(a,work,encode(rows))
        return json.loads(self.lab.receive(parent,job))

    def solve(self,previous=None):
        self.calls=0
        self.phase="复核期" if previous else "首报期"
        question=self.case["question"]
        if previous:
            question+=" 现在收到最新补令，某个部门新增了本批的文件。重查所有适用依据，使用最新生效版本。"
        rule='决定查哪些部门。返回 {"children":["B","C"]}，可选一个或两个，B管理库存、采购，C管理路线、运力。部门有时保管其他部门的文件。'
        if self.strict:
            rule+='可选增加 help 字段，填一个能力词向未知持有人匿名问询。可选增加 read:true 以读取本轮区域内其他节点发布的原始依据。'
        plan=self.call("A","plan",rule,question=question,local=self.docs["A"],previous=previous,
                       topics=sorted(set(t for a in "BCDEFG" for t in self.case["tags"][a])))
        evidence=[]
        if self.strict and isinstance(plan.get("help"),str) and plan["help"].strip():
            evidence=self.consult(plan["help"][:40].strip(),question)
        targets=pick(plan.get("children"),["B","C"],2)
        if targets:
            jobs=self.lab.dispatch("A",{k:question for k in targets})
            for a,job in jobs.items():
                evidence+=self.branch("A",a,job)
        if self.strict and plan.get("read") is True:
            found=self.board("A","retrieve",scope="region",target_id=self.area,query=self.phase,max_results=5)
            for item in found["items"]:
                evidence+=json.loads(item["body"])
        refs={r[0]:r for r in self.docs["A"]+evidence}
        if previous:
            refs.update({r[0]:r for r in previous["selected"]})
        ans=self.call("A","decide",'选择最终依据，按任务字段顺序返回 {"ids":[数字编号]}，每字段一个编号，缺失用0，不用算术。系统按字段调用计算器。注意跨部门的更新。',
                      question=question,records=list(refs.values()))
        ids=ans.get("ids",[])
        valid=isinstance(ids,list) and all(type(x) is int and x in refs for x in ids)
        if not valid:
            ids=[]
        fam=self.case["id"][0]
        result=calculate(fam,[refs[x][2] for x in ids]) if len(ids)==len(SLOTS[fam]) else None
        return dict(ids=ids,result=result,selected=[refs[x] for x in ids],available=sorted(refs))

    def execute(self):
        self.setup()
        first=self.solve()
        final=first
        if self.case["extra"]:
            for a,new in self.case["extra"].items():
                self.docs[a]=self.docs[a]+new  # Preserve first-round inputs in the trace.
            final=self.solve(first)
        return dict(first=first,final=final)


def trial(c,arm,model,gate):
    with Lab("tree",LINKS,lambda *a,**kw:None,inbox_capacity=64) as lab:
        t=Trial(lab,c,arm,model,gate)
        try:
            result=t.execute()
        except Exception as exc:
            result=dict(error=type(exc).__name__,detail=str(exc)[:160])
        return dict(id=c["id"],arm=arm,model=model.model,seconds=round(perf_counter()-t.start,3),
                    events=t.events,**result)


def main():
    p=argparse.ArgumentParser()
    p.add_argument("out",type=Path)
    p.add_argument("--live",action="store_true",required=True)
    p.add_argument("--count",type=int,default=6)
    args=p.parse_args()
    load_env()
    model=Model()
    check(model.model=="deepseek-flash" and model.base_url.startswith("https://api.deepseek.com"),"requires DeepSeek")
    gate=RequestWindow(3)
    cases=dataset(args.count)
    args.out.mkdir(parents=True,exist_ok=True)
    manifest=args.out/"cases.jsonl"
    body="".join(encode(c)+"\n" for c in cases)
    if manifest.exists():
        check(manifest.read_text(encoding="utf8")==body,"different dataset")
    else:
        manifest.write_text(body,encoding="utf8")
    path=args.out/"runs.jsonl"
    done=set()
    if path.exists():
        done={(r["id"],r["arm"]) for r in map(json.loads,path.read_text(encoding="utf8").splitlines())}
    with path.open("a",encoding="utf8") as log, ThreadPoolExecutor(3) as pool:
        queue=[pool.submit(trial,c,a,model,gate) for c in cases for a in c["order"] if (c["id"],a) not in done]
        for f in as_completed(queue):
            r=f.result()
            print(encode(r),file=log,flush=True)
            print(r["id"],r["arm"],r["seconds"],r.get("error","ok"),flush=True)


if __name__=="__main__":
    main()
