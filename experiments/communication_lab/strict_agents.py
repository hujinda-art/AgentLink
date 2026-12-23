"""Experiment 11. Local, read-only metadata for one dedicated Strict run."""
import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path


def snapshot(db, run_id, roster):
    if len(roster)!=len(set(roster)):
        raise ValueError("duplicate role")
    names = {s: i for i,s in enumerate(roster)}
    def role(s):
        return names.get(s, "-")
    def query(sql):
        return db.execute(sql,(run_id,)).fetchall()
    runs = query("SELECT admin,revision FROM board_runs WHERE id=?")
    if not runs or runs[0][0] != roster[0]:
        raise ValueError("expected experiment administrator as first role")
    tasks = []
    for tid,p,c,s,access,up,stage in query("""
        SELECT j.id,j.parent_id,j.child_id,j.status,j.workspace_access,u.upstream_id,j.stage
        FROM agent_tasks j JOIN board_tasks t ON t.task_id=j.id
        LEFT JOIN agent_subtasks u ON u.task_id=j.id
        WHERE t.run_id=? ORDER BY j.created_at"""):
        tasks.append(dict(task=tid[:8],source=role(p),target=role(c),status=s,access=access,
                          parent_task=up[:8] if up else None,stage=stage))
    entries = []
    for eid,scope,section,actor,v,state,target in query("""
        SELECT id,scope,section,author,version,state,target FROM board_entries
        WHERE run_id=? AND section<>'communication' ORDER BY rowid"""):
        seen = {role(s):i for s,i in db.execute(
            "SELECT reader,seen FROM board_readers WHERE entry_id=? AND seen>0",(eid,))}
        entries.append(dict(entry=eid[:8],scope=scope,section=section,actor=role(actor),
                            version=v,state=state,seen=seen,
                            room=target[:8] if scope=='room' else None))
    rooms = []
    for rid,actor,members,status,ttl,entry in query("""
        SELECT r.id,r.requester,r.members,r.state,r.ttl,p.entry FROM board_rooms r
        LEFT JOIN board_responses p ON p.room=r.id WHERE r.run_id=? ORDER BY r.rowid"""):
        rooms.append(dict(room=rid[:8],requester=role(actor),members=[role(s) for s in json.loads(members)],
                          status=status,ttl=ttl,help_ref=entry[:8] if entry else None))
    wakes = [dict(kind=k,recipient=role(s),claimed=t is not None,ref=ref[:8]) for k,s,t,ref
             in query("SELECT kind,recipient,taken,ref FROM board_wakes WHERE run_id=? ORDER BY rowid")]
    return dict(revision=runs[0][1],tasks=tasks,entries=entries,rooms=rooms,wakes=wakes)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--db",type=Path,default=Path("data/harness.db"))
    parser.add_argument("--run",required=True)
    parser.add_argument("--roles",nargs="+",required=True)
    args = parser.parse_args()
    with closing(sqlite3.connect(args.db.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("BEGIN")
        print(json.dumps(snapshot(db,args.run,args.roles),indent=2))
