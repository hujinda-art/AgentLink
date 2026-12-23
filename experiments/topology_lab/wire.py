from contextlib import contextmanager
from experiments.communication_lab.common import Lab, check
from .cases import NODES, LINKS


@contextmanager
def channels(topology, log):
    edges = LINKS[topology]
    mode = topology if topology in ('graph','hybrid') else 'tree'
    hybrid = mode == 'hybrid'
    with Lab(mode, edges[:-1] if hybrid else edges, log,
             peer_edges=['DE'] if hybrid else None, stage_timeout=260, inbox_capacity=64) as lab:
        jobs, cursor = {}, dict.fromkeys(NODES,0)
        if mode == 'tree':
            for u,v in edges:
                job = lab.dispatch(u,{v:'业务通信通道'})[v]
                jobs[u+v] = (job,lab.claim(v,job))

        def deliver(u,v,text):
            check(u+v in edges or v+u in edges,'edge')
            lab.serial += 1
            key = f'msg-{lab.serial}'
            if mode == 'tree':
                job = jobs.get(u+v,jobs.get(v+u))[0]
                seq = lab.host.send_task_message(lab.t[u],job,'note',text,key)['seq']
                page = lab.host.read_task_updates(lab.t[v],job,0)
                got = next(row['content']['text'] for row in page['updates'] if row['seq']==seq)
            else:
                lab.host.graph.send(lab.t[u],lab.group['graph_id'],lab.group['revision'],
                                    key,text,peer_id=lab.ids[v])
                box = lab.host.graph.read_messages(lab.t[v],cursor[v])
                got = box['messages'][-1]['text']
                cursor[v] = box['next_after']
            check(got == text,'payload mismatch')
            log('message',sender=u,receiver=v,text=got)
            return got
        yield deliver
        for (u,v),(job,work) in reversed(list(jobs.items())):
            lab.finish(v,work,'通道结束')
            lab.receive(u,job)
        if mode != 'tree':
            for v in NODES:
                lab.host.graph.read_messages(lab.t[v],cursor[v])


if __name__ == '__main__':
    for topology, edges in LINKS.items():
        with channels(topology,lambda *a,**kw: None) as send:
            for u,v in edges:
                send(u,v,u+v)
                send(v,u,v+u)
        print(topology,'ok')
