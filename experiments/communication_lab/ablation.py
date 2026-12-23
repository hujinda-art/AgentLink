"""Experiment 10. Mechanism checks with no paid calls or desktop clients."""
import json
from time import perf_counter

from .common import Lab, SessionExchange, check


def denied(action):
    try:
        action()
    except PermissionError:
        return True
    raise AssertionError("private operation unexpectedly allowed")


def run_case(arm, mode="hybrid", *, on_demand=False):
    """Two consecutive versions of the same decision, followed by a cold reader."""
    check(arm in ("D","E","F","G","G-exchange","G-L3"), arm)
    shortcut = arm.startswith(("F","G"))
    check(not shortcut or mode != "tree", "Tree has no peer shortcut")
    edges = ["AB","BC","BD"]
    now = [100.]
    def clock():
        return now[0]
    with Lab(mode,edges,lambda *a,**kw:None,peer_edges=["CD"] if shortcut else [],clock=clock) as lab:
        ids,t = lab.ids,lab.t
        if mode == "tree":
            lab.host.create_tree(t["A"],[t[x] for x in "BCD"],"star")
            lab.host.configure_tree(t["A"],"custom",[],[
                dict(parent_id=ids[p],child_id=ids[c]) for p,c in edges],1)
        revision = lab.host.collaboration_context(t["A"])["revision"]
        board = lab.host.board
        run = board.operator(ids["A"], revision, "open", admin_id=ids["A"],peer_tasks=False)["run_id"]
        def op(operation, **kw):
            return board.operator(ids["A"],revision,operation,run,**kw)
        def use(actor,operation,**kw):
            return board.agent(t[actor],operation,dict(run_id=run,**kw))
        def post(actor,target,scope,section,body,req):
            return use(actor,"publish",target_id=target,scope=scope,section=section,
                       body=body,title="核验",request_id=req)["entry_id"]
        def read(actor,ref):
            return use(actor,"read",entry_id=ref)["body"]
        if not shortcut:
            denied(lambda:post("D",ids["C"],"direct","exchange","denied","deny"))
        else:
            peers = lab.host.collaboration_context(t["D"])["connections"]
            check(any(p["target_id"]==ids["C"] and p["access"]=="exchange" for p in peers),peers)
            denied(lambda:lab.dispatch("D",{"C":"not allowed"}))
        members = [ids[x] for x in "BCD"]
        room = None
        approvals = 0
        if arm.startswith(("E","G")):
            params = dict(members=members,purpose="核验",ttl_seconds=120)
            if on_demand:
                room = use("C","request-room",request_id="join",**params)["room_id"]
                denied(lambda:post("D",room,"room","knowledge","denied","no"))
                use("A","review-room",room_id=room,action="approve")
                approvals = 1
            else:
                room = op("create-room",**params)["rooms"][0]["room_id"]
        scope = "room" if room else "direct"
        section = "knowledge" if room and arm!="G-exchange" else "exchange"
        target = room or ids["C"]
        if arm=="G-L3":
            params = dict(members=members,name="核验",deciders=[ids["D"]])
            target = op("create-region",**params,policy_revision=op("overview")["policy_revision"])["regions"][0]["region_id"]
            scope,section = "region","decision"
            denied(lambda:post("C",target,scope,section,"denied","no"))
        writes = forwards = 0
        for version in (1,2):
            body = f"private-V{version}"
            if arm=="D":
                relay=post("D",ids["B"],"direct","exchange",body,str(version))
                ref=post("B",ids["C"],scope,section,read("B",relay),str(version))
                forwards+=1
                writes+=2
            elif version==2 and section!="exchange":
                use("D","revise",entry_id=ref,expected_version=1,title="修订",body=body)
                writes+=1
            else:
                ref=post("D",target,scope,section,body,str(version))
                writes+=1
            if version==1:
                check(read("C",ref)==body,"initial")
        # Drop local reader state. The new host opens the same isolated database.
        board = SessionExchange(lab.store.connect,stage_timeout=240,clock=clock).board
        start=perf_counter()
        hits=use("C","search",scope=scope,section=section,target_id=target)["items"]
        latest=hits[-1]
        fresh=read("C",latest["entry_id"])=="private-V2"
        restore_ms=round((perf_counter()-start)*1000,2)
        check(fresh and latest["entry_id"]==ref,"stale")
        denied(lambda:read("A",ref))
        check(not use("A","search",query="private-")["items"],"search leak")
        if section!="exchange":
            check(use("C","read",entry_id=ref,version=1)["body"]=="private-V1","version")
        if scope=="region":
            op("close-region",region_id=target,policy_revision=op("overview")["policy_revision"])
            denied(lambda:read("C",ref))
        elif room:
            if on_demand:
                now[0]+=121
            else:
                op("room",action="revoke",room_id=room)
            denied(lambda:read("C",ref))
        return dict(topology=mode,arm=arm,writes=writes,relays=forwards,visible_entries=len(hits),
                    latest_version=latest["version"],fresh=fresh,restore_ms=restore_ms,
                    on_demand=on_demand,admin_approvals=approvals)


def suite():
    for mode in ("tree","graph","hybrid"):
        for arm in ("D","E"):
            yield run_case(arm,mode)
        yield run_case("E",mode,on_demand=True)
    for arm in ("F","G-exchange","G","G-L3"):
        yield run_case(arm)


if __name__=="__main__":
    for result in suite():
        print(json.dumps(result))
