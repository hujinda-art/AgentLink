"""Paired end-to-end pilot. No desktop sessions, tools, or real user data."""
import argparse
import json
import random
import statistics
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agent_harness.config import load_env
from agent_harness.model import Model
from .common import Lab


def cases(seed, count=6):
    rng = random.Random(seed)
    for kind in ("serial", "parallel", "reuse", "revision"):
        for i in range(count):
            data = [[rng.randrange(11, 95) for _ in range(4)] for _ in range(4)]
            rate = rng.randrange(3, 10)
            fee = rng.randrange(2, 11)
            change = ""
            if kind == "serial":
                x = rate
                for a, b, c, d in data:
                    x = (x * (a % 5 + 1) + b - c + d) % 101
                truth = [x]
                rule = f"起始 x={rate}。按原顺序每行(a,b,c,d)更新 x=(x*(a%5+1)+b-c+d)%101。%是取非负余数。输出[x的最终值]。"
            elif kind == "parallel":
                vals = [a*b-c*d for a,b,c,d in data]
                truth = vals + [sum(vals)]
                rule = "按行给出(a*b-c*d)及四行总和，即五个有符号整数。"
            else:
                rule = (f"两区各两行。行(a,b,c,d)的净额=(a+b-重复项)*汇率-扣费。"
                        f"若c为偶数则重复项=min(a,b)，否则为0。d>50时扣费{fee}，否则0。"
                        f"汇率v1={rate}。输出[前两行合计,后两行合计,总计,采用版本号整数]。")
                if kind == "revision":
                    rate += 2
                    change = f"更正：全部行采用v2汇率{rate}，覆盖v1。"
                vals = [(a+b-(min(a,b) if c%2 == 0 else 0))*rate - (fee if d>50 else 0) for a,b,c,d in data]
                truth = [sum(vals[:2]), sum(vals[2:]), sum(vals), 2 if change else 1]
            yield dict(id=f"{kind}-{i}", kind=kind, prompt=rule+json.dumps(data), change=change, truth=truth)


def score(raw, truth):
    """Preserve field-level diagnostics, without retaining model text."""
    result = dict(format_ok=False, correct_fields=0, fields=len(truth), exact=False)
    try:
        answer = json.loads(raw)["answer"]
    except (ValueError, KeyError, TypeError):
        return result
    if type(answer) is not list:
        return result
    result["format_ok"] = len(answer)==len(truth) and all(type(i) is int for i in answer)
    result["correct_fields"] = sum(type(a) is int and a==b for a,b in zip(answer,truth))
    result["exact"] = result["format_ok"] and answer==truth
    return result


def grade(raw, truth):
    return score(raw,truth)["exact"]


def predict(model, role, text, deadline, usage, oracle):
    if model is None:
        return json.dumps({"answer":oracle, "note":"check", "share":True})
    remaining = deadline-time.monotonic()
    if remaining <= 0:
        raise TimeoutError()
    payload = {"model": model.model, "messages":[
        {"role":"system","content":role+"。只返回JSON对象，其中answer是整数数组，note是最多60字的核算提示。"},
        {"role":"user","content":text}], "max_tokens":640, "temperature":0,
        "response_format":{"type":"json_object"}}
    if model.base_url.startswith("https://api.deepseek.com"):
        payload["thinking"] = {"type":"disabled"}
    request = urllib.request.Request(model.base_url+"/chat/completions", json.dumps(payload).encode(),
        {"Authorization":"Bearer "+model.key,"Content-Type":"application/json"})
    start = time.monotonic()
    with urllib.request.urlopen(request, timeout=min(70,remaining)) as response:
        result = json.load(response)
    u = result.get("usage") or {}
    usage.append(dict(role=role, elapsed=round(time.monotonic()-start,3),
        tokens=u.get("total_tokens"), inputs=u.get("prompt_tokens"), outputs=u.get("completion_tokens"),
        cached=u.get("prompt_cache_hit_tokens")))
    return result["choices"][0]["message"]["content"]


def trial(row, group, model=None):
    start = time.monotonic()
    deadline = start+210
    calls = []
    result = dict(case=row["id"], kind=row["kind"], group=group, calls=calls, passed=False, shared=False)

    def ask(role, notes="", revised=True):
        text = row["prompt"] + (row["change"] if revised else "") + "\n待核实的本题草稿：" + notes
        return predict(model, role, text, deadline, calls, row["truth"] if model is None else None)

    def finish(raw):
        result["elapsed"] = round(time.monotonic()-start,3)
        result.update(score(raw,row["truth"]))
        result["timed_out"] = time.monotonic() > deadline
        result["passed"] = not result["timed_out"] and result["exact"]
        return result

    def drafts(node):
        role = "逐行核算" if node=="C" else "独立复核规则和算术"
        return ask(role, revised=False)

    try:
        if group == "A":
            draft = ask("独立解题", revised=False)
            draft = ask("复核草稿并修正", draft)
            return finish(ask("最终核算交付", draft))
        if group == "B":
            with ThreadPoolExecutor(3) as pool:
                first = pool.submit(ask, "独立分析", "", False)
                c,d = pool.map(drafts, "CD")
                b = first.result()
            c = ask("复核草稿并修正", c)
            return finish(ask("最终核算交付",json.dumps([b,c,d],ensure_ascii=False)))
        if group not in ("C","D","E"):
            raise ValueError("unknown arm")
        with Lab("hybrid", ["AB","BC","BD"], lambda *a,**kw:None,peer_edges=[]) as lab:
            root = lab.ids["A"]
            board = lab.host.board
            if group in ("D","E"):
                run = board.operator(root,1,"open")["run_id"]
            if group=="E":
                room = board.operator(root,1,"create-room",run, members=[lab.ids[n] for n in "BCD"],
                                      purpose="核对草稿")["rooms"][0]["room_id"]
            outer = lab.dispatch("A",{"B":"分析"})["B"]
            b = lab.claim("B",outer)
            jobs = lab.dispatch("B",{"C":"逐行","D":"核对"},b)
            def worker(n):
                work = lab.claim(n,jobs[n])
                draft = drafts(n)
                if n=="D" and group=="E":
                    board.agent(lab.t[n],"publish",dict(run_id=run, request_id="draft", scope="room",
                                target_id=room, section="knowledge",title="独立复核",body=draft))
                lab.finish(n,work,draft)
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(worker, "CD"))
            inputs = [lab.receive("B", jobs[n]) for n in "CD"]
            interim = ask("分析两份草稿并更正", json.dumps(inputs,ensure_ascii=False))
            check = lab.dispatch("B",{"C":interim},b)["C"]
            work = lab.claim("C",check)
            notes = [inputs[0],work["instruction"]]
            if group=="E":
                hits = board.agent(lab.t["C"],"search",dict(run_id=run, scope="room",target_id=room))
                for item in hits["items"]:
                    notes.append(board.agent(lab.t["C"],"read",dict(run_id=run,entry_id=item["entry_id"]))["body"])
                    result["shared"] = True
            lab.finish("C",work,ask("复核草稿并修正",json.dumps(notes,ensure_ascii=False)))
            lab.finish("B",b,json.dumps([interim,lab.receive("B",check)],ensure_ascii=False))
            return finish(ask("最终核算交付",lab.receive("A",outer)))
    except Exception as exc:
        if model is None:
            raise
        result["error"] = type(exc).__name__ + str(getattr(exc,"code",""))
        return finish("")


def report(rows):
    for g in "ABCDE":
        batch = [r for r in rows if r["group"]==g]
        if not batch:
            continue
        counts = [c["tokens"] for r in batch for c in r["calls"]]
        print(g, len(batch), sum(r["passed"] for r in batch), "errors",sum("error" in r for r in batch),
              "median_s",round(statistics.median(r["elapsed"] for r in batch),2),
              "tokens",sum(counts) if counts and None not in counts else "unknown")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--live",action="store_true")
    p.add_argument("--seed",type=int,default=42)
    p.add_argument("--count",type=int,default=6)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--workers",type=int,default=2)
    args = p.parse_args()
    model = None
    if args.live:
        load_env()
        model = Model()
        if model.backend!="openai_compatible":
            p.error("live model required")
    args.out.parent.mkdir(exist_ok=True,parents=True)
    mode = model.model if model else "script"
    rows = [json.loads(l) for l in args.out.read_text(encoding="utf8").splitlines()] if args.out.exists() else []
    if any((r["model"],r["seed"],r.get("count",6))!=(mode,args.seed,args.count) for r in rows):
        p.error("output belongs to another model, seed or sample size")
    done = {(r["case"],r["group"]) for r in rows}
    jobs = [(row,g) for row in cases(args.seed,args.count) for g in "ABCDE" if (row["id"],g) not in done]
    random.Random(args.seed).shuffle(jobs)
    def one(job):
        return trial(*job,model) | dict(model=mode,seed=args.seed,count=args.count)
    with args.out.open("a",encoding="utf8") as stream, ThreadPoolExecutor(args.workers) as pool:
        while jobs:
            for r in pool.map(one,jobs[:args.workers]):
                stream.write(json.dumps(r)+"\n")
                stream.flush()
                rows.append(r)
                print(r["case"],r["group"],r["passed"],r.get("error",""),flush=True)
            if len(rows)>=3 and all("error" in r for r in rows[-3:]):
                raise SystemExit("three consecutive errors")
            jobs = jobs[args.workers:]
    report(rows)


if __name__ == "__main__":
    main()
