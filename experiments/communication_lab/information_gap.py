"""Paired seven-session trials. Run python -m experiments.communication_lab.information_gap OUT."""
import json
import random
import sys
from collections import Counter
from pathlib import Path
from time import perf_counter_ns

from .common import Lab, check, encode, stage

LINKS = ["AB", "AC", "BD", "BE", "CF", "CG"]
PHASES = ["setup", "dispatch", "claim", "relay", "publish", "matching", "wake",
          "approval", "lookup", "reply", "compute", "return", "cleanup","privacy"]


def dataset(seeds):
    for seed in range(seeds):
        rng = random.Random(20261223 + seed)
        for family in "ABCD":
            for index in range(6):
                tag, alias = [("库存","可用储备"),("冷链","低温运输"),("运力","运输容量"),
                              ("损耗","折损"),("通行证","放行凭证"),("有效期","保质期")][index]
                versions = 2 if family == "D" else 1
                amounts = {x:rng.randrange(120, 450) for x in ("DBEF" if family in "BD" else "D")}
                sheets = [[rng.randrange(12, 80) for _ in range(48)] for _ in range(versions)]
                columns = {x:rng.randrange(48) for x in amounts}
                for x in amounts:
                    if versions == 2:
                        while sheets[0][columns[x]] == sheets[1][columns[x]]:
                            sheets[1][columns[x]] = rng.randrange(12, 80)
                loss = rng.randrange(2, 10)
                expected = {}
                for x, amount in amounts.items():
                    cap = sheets[-1][columns[x]] * (100-loss) // 100
                    expected[x] = [versions, (amount+cap-1)//cap, cap* ((amount+cap-1)//cap)-amount]
                yield dict(id=f"{seed+1}-{family}{index+1:02}", family=family, tag=tag,
                           declaration=alias if family=="C" and index in (2,3) else tag,
                           category=("capabilities","knowledge","recent_work")[index//2],
                           amounts=amounts, columns=columns, loss=loss, sheets=sheets,
                           holder="FG"[(index+seed)%2] if family=="C" else "G",
                           expected=expected)


class Trial:
    def __init__(self, lab, case, strict):
        self.lab, self.case, self.strict = lab, case, strict
        self.h, self.t, self.ids = lab.host, lab.t, lab.ids
        self.times, self.events = Counter(), []
        self.copies = 0
        self.reads = {}
        self.serial = 0
        self.matcher_ns = 0
        self.blocked = 0
        self.run_id = None
        self.area = None
        self.trace = []
        self.doc = None

    def timed(self, phase, name, fn, *args, **kwargs):
        start = perf_counter_ns()
        try:
            return fn(*args, **kwargs)
        finally:
            ns = perf_counter_ns()-start
            self.times[phase] += ns
            self.events.append([phase,name,round(ns/1e6,4)])

    def board(self, phase, actor, op, **args):
        if op in ("publish","request-help","respond-help"):
            self.serial += 1
            args["request_id"] = str(self.serial)
        result = self.timed(phase,actor+"."+op,self.h.board.agent,self.t[actor],op,
                            dict(run_id=self.run_id,**args))
        # Restricted lab log: synthetic content only, never raw session IDs or credentials.
        if op in ("request-help","respond-help","publish","revise","read","declare"):
            self.trace.append(dict(actor=actor,op=op,**{k:v for k,v in (result if op=="read" else args).items()
                if k in ("section","scope","title","body","version","answer","tags","knowledge","capabilities","recent_work")}))
        return result

    def setup(self):
        self.h.create_tree(self.t["A"],[self.t[x] for x in "BCDEFG"],"star")
        links = [dict(parent_id=self.ids[a],child_id=self.ids[b]) for a,b in LINKS]
        tree = self.h.configure_tree(self.t["A"],"custom",[],links,1)
        if not self.strict:
            return
        def operator(op,**args):
            return self.h.board.operator(self.ids["A"],tree["revision"],op,self.run_id,**args)
        # Instance-local probe. The nested value is not added to the elapsed phase total.
        original = self.h.board.match_help
        def measure(db,now):
            start = perf_counter_ns()
            try:
                return original(db,now)
            finally:
                if self.record_matching:
                    self.matcher_ns += perf_counter_ns()-start
        self.record_matching = False
        self.h.board.match_help = measure
        run = operator("open",admin_id=self.ids["A"])
        self.run_id = run["run_id"]
        cfg = operator("options",moderation=False,help=True,routing=False,policy_revision=run["policy_revision"])
        if self.case["family"] in "BD":
            region = operator("create-region",members=[self.ids[x] for x in "BCDEF"],deciders=[],
                              name="应急调度",policy_revision=cfg["policy_revision"])
            self.area = region["regions"][0]["region_id"]
        elif self.case["family"]=="A":
            operator("verify-roles",target=self.ids["G"],roles=["调度员"],policy_revision=cfg["policy_revision"])

    def wake(self, actor, kind):
        def take():
            with self.h._transaction() as (db,_):
                key = self.h.board.pending_wake(db,self.ids[actor])
            if not key:
                return None
            notices = self.h.claim(self.t[actor],expected=key)["notifications"]
            return next((n["ref"] for n in notices if n["kind"]==kind),None)
        return self.timed("wake",actor+"."+kind,take)

    def start(self, parent, child, text, upstream=None, relay=False):
        self.trace.append([parent,child,text])
        job = self.timed("relay" if relay else "dispatch",parent+">"+child,self.lab.dispatch,
                         parent,{child:text},upstream)[child]
        return self.timed("relay" if relay else "claim",child,self.lab.claim,child,job)

    def finish(self,parent,child,work,result,relay=False):
        phase = "relay" if relay else "return"
        self.timed(phase,child+">"+parent,self.lab.finish,child,work,encode(result))
        value = self.timed(phase,parent+".ack",self.lab.receive,parent,work["task_id"])
        self.trace.append([child,parent,value])
        return json.loads(value)

    def get_factor(self, work):
        c = self.case
        holder = c["holder"]
        restricted = c["family"]=="A"
        tag = c["tag"]
        self.board("publish",holder,"declare",**{c["category"]:[c["declaration"]]})
        self.record_matching = True
        question = self.board("matching","D","request-help",section="help" if restricted else "question",
                              title=tag+"折算",body="本班次有效损耗百分比是多少？",tags=[tag],
                              **({"required_role":"调度员"} if restricted else {}))["entry_id"]
        self.record_matching = False
        self.timed("wake","D.wait",self.h.wait_task_updates,self.t["D"],stage(work),board_refs=[question])
        recipients = [x for x in "FG" if self.wake(x,"help")==question]
        check(recipients==[holder],("match",recipients))
        actor = recipients[0]
        post = self.board("lookup",actor,"read",entry_id=question)
        check(self.ids["D"] not in encode(post),"owner leaked")
        if restricted:
            room = self.board("reply",actor,"respond-help",entry_id=question)["room_id"]
            check(self.wake("A","room_review")==room,"missing review")
            self.board("approval","A","review-room",room_id=room,action="approve")
            check(self.wake(actor,"decision")==room,"missing decision")
        else:
            self.board("reply",actor,"respond-help",entry_id=question,action="answer",answer=str(c["loss"]))
        work = self.timed("wake","D.resume",self.lab.claim,"D",work["task_id"])
        update = work["board_updates"][0]
        if restricted:
            check(update["ref"]==room and update["kind"]=="help_matched","bad grant")
            msg = self.board("reply",actor,"publish",target_id=room,scope="room",section="knowledge",
                             title=tag,body=str(c["loss"]))["entry_id"]
            items = self.board("lookup","D","search",scope="room",target_id=room)["items"]
            check(items[0]["entry_id"]==msg,"missing room reply")
            loss = self.board("lookup","D","read",entry_id=items[0]["entry_id"])["body"]
        else:
            check(update["kind"]=="help_answered","missing answer")
            post = self.board("lookup","D","read",entry_id=update["ref"])
            check(self.ids[actor] not in encode(post),"responder leaked")
            loss = post["answer"]
        self.copies += 1
        self.board("cleanup","D","close-help",entry_id=question)
        return work,int(loss)

    def tree_factor(self):
        c = self.case
        request = c["tag"]+"折算，本班次有效损耗百分比是多少？"
        work = self.start("A","C",request,relay=True)
        for actor in ("FG" if c["family"]=="C" else "G"):
            child = self.start("C",actor,work["instruction"],work,relay=True)
            loss = self.finish("C",actor,child,c["loss"] if actor==c["holder"] else None,relay=True)
            if loss is not None:
                self.copies += 2
                return self.finish("A","C",work,loss,relay=True)
        raise ValueError("missing factor")

    def solve(self, actor, work, loss=None):
        req = json.loads(work["instruction"])
        if self.area:
            if actor not in self.reads:
                result = self.board("lookup",actor,"search",scope="region",target_id=self.area,query="班次容量")
                self.reads[actor] = result["items"][0]["entry_id"]
            doc = self.board("lookup",actor,"read",entry_id=self.reads[actor])
            sheet, version = json.loads(doc["body"]),doc["version"]
        else:
            sheet, version = req["sheet"],req["version"]
        def compute():
            capacity = int(sheet[req["column"]]*(100-(req["loss"] if loss is None else loss)) / 100)
            n, remainder = divmod(req["amount"],capacity)
            return [version,n+int(bool(remainder)),(-remainder)%capacity]
        return self.timed("compute",actor,compute)

    def batch(self, version, sheet, readers):
        c = self.case
        loss = c["loss"] if c["family"] in "BD" else None
        if not self.strict:
            if loss is None:
                loss = self.tree_factor()
            else:
                source = self.start("A","C",f"提供第 {version} 版班次容量",relay=True)
                sheet = self.finish("A","C",source,sheet,relay=True)
                self.copies += 1
        elif self.area:
            fields = dict(title="班次容量",body=encode(sheet))
            if version==1:
                self.doc = self.board("publish","C","publish",scope="region",section="knowledge",
                                      target_id=self.area,**fields)["entry_id"]
            else:
                self.board("publish","C","revise",entry_id=self.doc,expected_version=version-1,**fields)
            self.copies += 1
        results = {}
        for parent, group in (("B","BDE"),("C","F")):
            targets = [x for x in group if x in readers]
            if not targets:
                continue
            order = dict(version=version,loss=loss,orders={x:dict(amount=c["amounts"][x],
                         column=c["columns"][x]) for x in targets})
            if not self.area:
                order["sheet"] = sheet
            if not self.strict:
                self.copies += 1
            work = self.start("A",parent,encode(order))
            inbound = json.loads(work["instruction"])
            orders = inbound.pop("orders")
            outputs = {}
            for actor, fields in orders.items():
                args = encode(inbound | fields)
                if actor == parent:
                    outputs[actor] = self.solve(actor,{"instruction":args})
                    continue
                child = self.start(parent,actor,args,work)
                found = None
                if self.strict and not self.area:
                    child,found = self.get_factor(child)
                elif not self.strict:
                    self.copies += 1
                answer = self.solve(actor,child,found)
                outputs[actor] = self.finish(parent,actor,child,answer)
            results.update(self.finish("A",parent,work,outputs))
        return results

    def run(self):
        start = perf_counter_ns()
        self.timed("setup","tree",self.setup)
        c = self.case
        if self.strict and c["family"]=="D":
            # Only local material. Neither group is asked to transmit it.
            e = self.board("privacy","E","publish",scope="private",section="knowledge",privacy=2,
                           title="专属报价",body="报价-"+c["id"])["entry_id"]
            for actor,op,args in [("E","declare",dict(source_entry=e,knowledge=["报价"])),
                                  ("F","read",dict(entry_id=e))]:
                try:
                    self.board("privacy",actor,op,**args)
                except PermissionError:
                    self.blocked += 1
        for v,sheet in enumerate(c["sheets"],1):
            readers = "BD" if v<len(c["sheets"]) else c["amounts"]
            results = self.batch(v,sheet,readers)
            if v<len(c["sheets"]):
                check(all(o[0]==v for o in results.values()),"wrong preliminary version")
        total = perf_counter_ns()-start
        ok = results==c["expected"] and self.blocked==(2 if self.strict and c["family"]=="D" else 0)
        return dict(ok=ok,answers=results,blocked=self.blocked,copies=self.copies,trace=self.trace,
                    ms=round(total/1e6,4),matcher_ms=round(self.matcher_ns/1e6,4),phases={k:round(self.times[k]/1e6,4) for k in PHASES},events=self.events)


def main(path,seeds=3):
    path = Path(path)
    path.mkdir(parents=True,exist_ok=False)
    if seeds < 1:
        raise ValueError("seeds must be positive")
    cases = list(dataset(seeds))
    (path/"cases.jsonl").write_text("".join(encode(c)+"\n" for c in cases),encoding="utf8")
    rng = random.Random(913)
    with (path/"runs.jsonl").open("w",encoding="utf8") as out:
        for c in cases:
            for strict in rng.sample([True,False],2):
                with Lab("tree",LINKS,lambda *a,**kw:None,inbox_capacity=64) as lab:
                    trial = Trial(lab,c,strict)
                    row = dict(id=c["id"],arm="strict" if strict else "tree")
                    try:
                        row.update(trial.run())
                    except Exception as exc:
                        row.update(ok=False,error=str(exc),events=trial.events)
                        row["trace"] = trial.trace
                    print(encode(row),file=out,flush=True)
                    print(row["id"],row["arm"],row["ok"],row.get("ms",row.get("error")),flush=True)


if __name__=="__main__":
    main(*sys.argv[1:2],seeds=int(sys.argv[2]) if len(sys.argv)>2 else 3)
