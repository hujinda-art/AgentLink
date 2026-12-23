"""Offline integrity checks and pilot summary. No model access."""
import json
import sys
from collections import Counter
from pathlib import Path

from experiments.communication_lab.common import check
from .cases import NODES, LINKS, grade, dataset, audit


def inspect(path):
    rows = [json.loads(line) for line in path.read_text(encoding='utf8').splitlines()]
    results = [r for r in rows if r['event']=='result']
    check(len(results)==1,path)
    r = results[0]
    exp,top = r['exp'],r['top']
    check(path.stem==f'{exp}-{top}',path)
    check(grade(exp,r['final'],r['draft'])==r['points'],path)
    check(sum(r['points'].values())==r['score'],path)
    msgs = [x for x in rows if x['event']=='message']
    check(len(msgs)==r['messages'],path)
    for x in msgs:
        u,v=x['sender'],x['receiver']
        check(u+v in LINKS[top] or v+u in LINKS[top],path)
    starts = [x for x in rows if x['event']=='start']
    check(Counter(x['node'] for x in starts)==Counter(r['calls']),path)
    check(sum(x['event'] in ('action','late') for x in rows)==len(starts),path)
    check(sum(x['event']=='change' for x in rows)==int(r['draft'] is not None),path)
    # Only count messages already supplied to A before it acted.
    seen = [msg for x in starts if x['node']=='A' for source,msg in x['batch'] if source in NODES]
    work = {n:set() for n in NODES}
    correct = set()
    if exp==24:
        truth = {k:audit(v) for k,v in dataset(24)[1]['A'].items()}
        for x in rows:
            if x['event']!='action' or x['error']:
                continue
            claimed = json.loads(x['raw']).get('work',{})
            if isinstance(claimed,dict):
                for key,val in claimed.items():
                    if key in truth:
                        work[x['node']].add(key)
                        if val==truth[key]:
                            correct.add(key)
        detail = '自报仓数 '+'/'.join(str(len(s)) for s in work.values())+f'，曾算对 {len(correct)} 仓'
    elif exp==25:
        codes = ['BP74','CN31','DV85','EX63']
        detail = f'已读凭证 {sum(any(c in msg for msg in seen) for c in codes)}/4'
    else:
        detail = ('A 读到 K82' if any('K82' in msg for msg in seen) else
                  '已触发变更' if r['draft'] else '未交初稿')
    r.update(detail=detail, rejected=sum(x['event']=='reject' for x in rows),
             de=sum({x['sender'],x['receiver']}=={'D','E'} for x in msgs))
    return r


def table(root):
    labels = dict(star='星型',tree='分层树',chain='链式',graph='全连接图',hybrid='混合')
    lines = ['|实验|拓扑与记录|提交|耗时或停止时间(s)|得分|调用次数 A/B/C/D/E|Jain|消息|过程观察|',
             '|---|---|---|---:|---:|---|---:|---:|---|']
    for exp in (24,25,26):
        for top in LINKS:
            name = f'{exp}-{top}.jsonl'
            r = inspect(root/name)
            calls = '/'.join(str(r['calls'][n]) for n in NODES)
            state = '已交' if r['submitted'] else '未交'
            lines.append(f"|{exp}|[{labels[top]}]({root.name}/{name})|{state}|{r['seconds']:.2f}|"
                         f"{r['score']:g}|{calls}|{r['jain']:.3f}|{r['messages']}|{r['detail']}|")
    return '\n'.join(lines)


if __name__=='__main__':
    print(table(Path(sys.argv[1])))
