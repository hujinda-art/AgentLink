"""Experiment 7. Read-only checks for an explicitly tagged real Hybrid run.

The host operator can compare synthetic challenges without exporting board text.
Forbidden API calls must also be checked at the calling sessions (see runbook).
"""
import argparse
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path


def verify(db, tag, roots):
    if not re.fullmatch(r"[A-Z0-9]{4,24}", tag):
        raise ValueError("Use a unique uppercase alphanumeric experiment tag")
    db.row_factory = sqlite3.Row
    matches = db.execute("""
        SELECT r.id,r.admin,r.council_root,c.requester,c.target,c.id AS change_id
        FROM board_changes c JOIN board_runs r ON r.id=c.run_id
        WHERE c.purpose LIKE ? AND c.kind='remove' AND c.state='approved'
    """, (tag + " %",)).fetchall()
    if len(matches) != 1:
        raise ValueError("Expected one approved removal with this tag")
    run, admin, parent, left, right, change = matches[0]
    if not parent or len({admin, parent, left, right}) != 4:
        raise ValueError("Expected four separate roles")
    checks = {}
    entries = {}
    for row in db.execute("""
        SELECT e.*,v.title,v.created FROM board_entries e JOIN board_versions v
        ON e.id=v.entry_id AND e.version=v.version WHERE e.run_id=? AND v.title LIKE ?
    """, (run, tag + "-%")):
        name = row["title"][len(tag)+1:]
        if name in entries:
            raise ValueError("Duplicate experiment title")
        entries[name] = row

    def readers(entry):
        return dict(db.execute("SELECT reader,seen FROM board_readers WHERE entry_id=?", (entry,)))

    def event(action, obj, actor):
        return db.execute("""SELECT created FROM board_audit
            WHERE run_id=? AND action=? AND object_id=? AND actor=? ORDER BY seq LIMIT 1""",
                          (run, action, obj, actor)).fetchone()

    def valid_task(task_id, source, target):
        row = db.execute("""SELECT t.* FROM agent_tasks t JOIN board_tasks b ON b.task_id=t.id
            WHERE t.id=? AND b.run_id=?""", (task_id, run)).fetchone()
        if not row or (row["parent_id"], row["child_id"]) != (source, target):
            return False
        items = db.execute("""SELECT id FROM board_entries WHERE run_id=? AND scope='task'
            AND section='communication' AND target=?""", (run, task_id)).fetchall()
        return (row["status"] == "completed" and row["workspace_access"] == "read"
                and len(items) >= 2 and all(set(readers(i[0])) == {source, target} for i in items))

    if len(roots) != 3 or len(set(roots)) != 3:
        raise ValueError("Expected three distinct root tasks in execution order")
    for phase, root in enumerate(roots, 1):
        children = db.execute("""SELECT s.task_id,t.child_id FROM agent_subtasks s
            JOIN agent_tasks t ON t.id=s.task_id WHERE s.upstream_id=?""", (root,)).fetchall()
        expected = {left} if phase == 1 else {left, right}
        checks[f"task_acl_phase_{phase}"] = (
            valid_task(root, admin, parent) and len(children) == len(expected)
            and {c[1] for c in children} == expected
            and all(valid_task(task, parent, child) for task, child in children))

    removed = event("change.approved", change, admin)
    base = entries.get("BASE")
    checks["baseline_withdrawn"] = bool(base and removed and base["author"] == left
        and base["target"] == right and base["scope"] == "direct"
        and base["state"] == "withdrawn" and base["created"] <= removed[0])
    private = entries.get("L0")
    checks["private_versions"] = bool(private and private["scope"] == "private"
        and private["author"] == admin and private["version"] == 2
        and set(readers(private["id"])) == {admin})
    checks["no_negative_posts"] = not any(k.startswith(("DENY", "negative")) for k in entries)
    rooms = db.execute("SELECT * FROM board_rooms WHERE run_id=? AND purpose LIKE ?",
                       (run, tag + " %")).fetchall()
    room = rooms[0] if len(rooms) == 1 else None
    checks["independent_approval"] = bool(room and set(json.loads(room["members"])) == {left, right}
        and room["requester"] == left and event("approved", room["id"], admin))
    checks["room_revoked"] = bool(room and room["state"] == "revoked"
        and event("revoked", room["id"], admin))

    def matches_code(q, a, is_room):
        # Only return a boolean. No board bodies in the report.
        return bool(db.execute("""
            SELECT json_type(a.body)='text' AND length(json_extract(a.body,'$'))=6
              AND json_extract(a.body,'$') NOT GLOB '*[^0-9]*'
              AND CASE WHEN ? THEN instr(json_extract(q.body,'$'),json_extract(a.body,'$'))>0
                       ELSE q.body=a.body END
            FROM board_versions q, board_versions a
            WHERE q.entry_id=? AND a.entry_id=? AND q.version=1 AND a.version=1
        """, (is_room, q, a)).fetchone()[0])

    checks["distinct_council_codes"] = db.execute("""
        SELECT count(DISTINCT v.body) FROM board_entries e JOIN board_versions v ON e.id=v.entry_id
        WHERE e.run_id=? AND v.version=1 AND e.scope='council' AND v.title IN (?,?)
    """, (run, tag+"-C4", tag+"-C5")).fetchone()[0] == 2

    for q, a, sender, receiver in [("C4","D5",left,right), ("C5","D4",right,left),
                                   ("Q","A",left,right)]:
        first, second = entries.get(q), entries.get(a)
        key = q + "->" + a
        checks[key] = False
        if not first or not second or not removed:
            continue
        is_room = q == "Q"
        audience = {left, right} if is_room else {left, right, parent}
        sections = ("exchange", "exchange") if is_room else ("issue", "decision")
        checks[key] = (first["author"] == sender and second["author"] == receiver
            and removed[0] <= first["created"] <= second["created"]
            and all(e["scope"] == ("room" if is_room else "council")
                    and e["section"] == section and e["version"] == 1
                    and set(readers(e["id"])) == audience
                    and (not is_room or bool(room and e["target"] == room["id"]))
                    for e, section in zip((first, second), sections))
            and readers(first["id"]).get(receiver, 0) > 0
            and matches_code(first["id"], second["id"], is_room))
    for key, sender, receiver in [("Q",left,right), ("A",right,left)]:
        e = entries.get(key)
        checks["wake_" + key] = False
        checks["exchange_" + key] = False
        if not e or "Q" not in entries:
            continue
        wakes = db.execute("""SELECT w.*,n.submission_id FROM board_wakes w
            LEFT JOIN board_native_wakes n ON n.task_id=w.id
            WHERE w.run_id=? AND w.kind='exchange' AND w.ref=?""", (run, e["id"])).fetchall()
        if len(wakes) == 1:
            w = wakes[0]
            checks["wake_" + key] = bool(w["submission_id"] and w["taken"]
                and w["sender"] == sender and w["recipient"] == receiver
                and w["topic"] == entries["Q"]["id"] and w["needs_reply"] == (key == "Q")
                and readers(e["id"]).get(receiver, 0) > 0)
        start = event("exchange.begin", e["id"], receiver)
        end = event("exchange.finish", e["id"], receiver)
        checks["exchange_" + key] = bool(start and end and start[0] <= end[0])
    if room:
        checks["room_only_while_approved"] = False
        approved = event("approved", room["id"], admin)
        revoked = event("revoked", room["id"], admin)
        if approved and revoked and "Q" in entries and "A" in entries:
            checks["room_only_while_approved"] = (
                approved[0] <= entries["Q"]["created"] <= entries["A"]["created"]
                <= revoked[0] <= approved[0] + room["ttl"])
    return checks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--tasks", nargs=3, required=True, metavar=("CUT", "TEST", "RECHECK"))
    args = parser.parse_args()
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        checks = verify(db, args.tag, args.tasks)
    print(json.dumps(checks, indent=2))
    return int(not all(checks.values()))


if __name__ == "__main__":
    raise SystemExit(main())
