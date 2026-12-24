"""Topology-neutral identity, routing and dispatch. Grants are checked again at enqueue."""

import json

from .session_protocol import _text
from .session_topology import topology_of


class Collaboration:
    def collaboration_context(self, token):
        with self._transaction() as (db, staged):
            actor = self._session(db, token)
            self._expire(db, staged)
            group = self._session_tree(db, actor)
            graph = group["graph_id"] if group else None
            peers = []
            for row in db.execute(
                """SELECT b.id,b.parent_id,b.child_id,s.label,p.body,p.published_at,
                r.backend,r.model_name,c.knowledge_bases,w.session_id AS known_worker
                FROM agent_bindings b JOIN agent_sessions s ON s.id=CASE
                WHEN b.parent_id=? THEN b.child_id ELSE b.parent_id END
                LEFT JOIN agent_session_profiles p ON p.session_id=s.id
                LEFT JOIN agent_session_runtime r ON r.session_id=s.id
                LEFT JOIN agent_session_capabilities c ON c.session_id=s.id
                LEFT JOIN agent_session_workers w ON w.session_id=s.id
                WHERE b.active=1 AND ? IN (b.parent_id,b.child_id) ORDER BY b.id""",
                (actor, actor),
            ):
                out = row["parent_id"] == actor
                target = row["child_id"] if out else row["parent_id"]
                reverse = db.execute(
                    """SELECT 1 FROM agent_bindings
                    WHERE active=1 AND parent_id=? AND child_id=?""",
                    (target, actor),
                ).fetchone()
                if (
                    not out
                    and db.execute(
                        "SELECT 1 FROM agent_bindings WHERE active=1 AND parent_id=? AND child_id=?",
                        (actor, target),
                    ).fetchone()
                ):
                    continue
                access = "write" if out else "exchange"
                peers.append(
                    dict(
                        target_id=target,
                        label=row["label"],
                        relation=(
                            "parent" if not out else "peer" if reverse else "child"
                        ),
                        access=access,
                        can_delegate=access in ("read", "write"),
                        binding_id=row["id"] if out else None,
                        **self._profile_view(db, row, target),
                    )
                )
            tasks = [
                dict(t)
                for t in db.execute(
                    """SELECT id AS task_id,stage,attempt,parent_id,status,
                workspace_access,max(0,overall_deadline_at-?) AS remaining_seconds
                FROM agent_tasks WHERE child_id=? AND status IN ('running','overdue','waiting_subtask','resumable')""",
                    (self._clock(), actor),
                )
            ]
            info = {"mode": "off"}
            roles = ["member"]
            if any(p["can_delegate"] for p in peers):
                roles.append("delegator")
            identity = db.execute(
                """SELECT s.label,p.body FROM agent_sessions s
                LEFT JOIN agent_session_profiles p ON p.session_id=s.id WHERE s.id=?""",
                (actor,),
            ).fetchone()
            if group and group["manager_id"] == actor:
                roles.append("graph_manager")
            if (
                group
                and topology_of(graph) != "graph"
                and not any(p["relation"] == "parent" for p in peers)
            ):
                roles.append("root")
            return dict(
                session_id=actor,
                label=identity["label"],
                roles=roles,
                topology=topology_of(graph),
                profile=json.loads(identity["body"]) if identity["body"] else None,
                graph_id=graph,
                revision=group["revision"] if group else 0,
                connections=peers,
                current_tasks=tasks,
                board=info,
                **self._own_role(db, actor),
            )

    def dispatch_task(self, token, data):
        if set(data) - {
            "tasks",
            "revision",
            "request_id",
            "graph_id",
            "upstream",
            "dispatch_policy",
        }:
            raise ValueError("未知派发字段")
        revision = data.get("revision")
        if type(revision) is not int or revision < 0:
            raise ValueError("需要拓扑版本")
        tasks = data.get("tasks")
        if not isinstance(tasks, list) or not 1 <= len(tasks) <= 31:
            raise ValueError("请选择 1 至 31 个目标")
        prepared = []
        for item in tasks:
            if (
                not isinstance(item, dict)
                or "target_id" not in item
                or "child_id" in item
            ):
                raise ValueError("需要 target_id")
            item = dict(item)
            item["child_id"] = item.pop("target_id")
            item.setdefault("workspace_access", "read")
            prepared.append(item)
        graph = data.get("graph_id")
        if graph is not None:
            graph = _text(graph, "graph_id", limit=64)
        return self._dispatch_tasks(
            token,
            prepared,
            data.get("upstream"),
            revision,
            _text(data.get("request_id"), "request_id", limit=64),
            True,
            graph_id=graph,
            dispatch_policy=data.get("dispatch_policy", "atomic"),
            require_upstream=True,
        )
