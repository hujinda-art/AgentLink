"""Logical backend matrix, real host APIs with simulated native callbacks."""
from itertools import product
from pathlib import Path
import json
import sys
from .acceptance import select
from .common import Lab, Trace, check

CLIENTS = ["codex","deepseek-harness","opencode"]


def run(log):
    scores = {}
    for sender,recipient in product(CLIENTS,repeat=2):
        with Lab("tree",["AB"],log) as lab:
            for who,backend in zip("AB",(sender,recipient)):
                lab.host.configure_runtime(lab.t[who],backend,"fixture",False,
                    conversation={"session_id":"native-"+who})
            for i in range(5):
                payload=f"{sender}→{recipient}|中文校验🌊|{i}"
                job=lab.dispatch("A",{"B":payload})["B"]
                work=lab.claim("B",job)
                check(work["instruction"]==payload,"wrong instruction")
                check(lab.host.claim(lab.t["B"]) is None,"duplicate claim")
                lab.finish("B",work,payload)
                check(lab.receive("A",job)==payload,"wrong result")
            scores[sender+"→"+recipient]=5
    return scores


if __name__=="__main__":
    source,output=sys.argv[1:]
    select(source)
    path=Path(output)/(source+"-clients.json")
    with path.with_suffix(".jsonl").open("x",encoding="utf8") as stream:
        path.write_text(json.dumps(run(Trace(stream)),ensure_ascii=False,indent=2),encoding="utf8")
