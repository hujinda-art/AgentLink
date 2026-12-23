"""Validate session topologies before changing any routes."""

from itertools import combinations


def topology_of(graph_id):
    """Graph IDs scope mail, receipts and routes. Old graph IDs are plain UUIDs."""
    if not graph_id:
        return "tree"
    return "hybrid" if graph_id.startswith("hybrid-") else "graph"


def hybrid_routes(roster, links, edges):
    peers = graph_edges(roster, "custom", edges)
    if not isinstance(links, list):
        raise ValueError("links 必须为父子关系列表")
    parents = {}
    for link in links:
        if not isinstance(link, dict) or link.keys() != {"parent_id", "child_id"}:
            raise ValueError("层级边需要 parent_id 和 child_id")
        parent, child = link["parent_id"], link["child_id"]
        if parent not in roster or child not in roster or parent == child:
            raise ValueError("父子必须是两个不同的组内成员")
        if child in parents:
            raise ValueError("每个节点至多一个上级，不能重复绑定")
        parents[child] = parent
    for child in parents:
        path = [child]
        while path[-1] in parents:
            ancestor = parents[path[-1]]
            if ancestor in path:
                raise ValueError("层级边形成环 " + " → ".join(path + [ancestor]))
            if tuple(sorted((ancestor, child))) in peers:
                raise ValueError("祖先和后代之间不能建立平级连接")
            path.append(ancestor)
    return {(p, c) for c, p in parents.items()} | peers | {(b, a) for a, b in peers}


def graph_edges(roster, template, edges):
    """Each unordered edge is stored once here and expanded into two delivery routes."""
    if not 2 <= len(roster) <= 32 or len(set(roster)) != len(roster):
        raise ValueError("Graph 需要 2 至 32 个不同会话")
    if not isinstance(edges, list):
        raise ValueError("edges 必须为连接列表")
    if template != "custom" and edges:
        raise ValueError("只有自定义图可以指定连接")
    if template == "mesh":
        pairs = combinations(roster, 2)
    elif template == "ring":
        pairs = zip(roster, roster[1:] + roster[:1])
    elif template == "custom":
        pairs = []
        for edge in edges:
            if not isinstance(edge, dict) or edge.keys() != {"source_id", "target_id"}:
                raise ValueError("每条连接必须包含 source_id 和 target_id")
            a, b = edge["source_id"], edge["target_id"]
            if a == b or a not in roster or b not in roster:
                raise ValueError("只能连接组内两个不同的节点")
            pairs.append((a, b))
    else:
        raise ValueError("图模板必须为 mesh、ring 或 custom")
    result = {tuple(sorted(pair)) for pair in pairs}
    if template == "custom" and len(result) != len(edges):
        raise ValueError("双向连接只需指定一次")
    return result


def group_routes(roster, topology, template, links, edges):
    if topology == "hybrid":
        if template != "custom":
            raise ValueError("Hybrid 仅支持 custom 布局")
        return hybrid_routes(roster, links, edges)
    if topology == "tree":
        if edges:
            raise ValueError("树型只接受父子关系")
        return tree_links(roster[0], set(roster), roster, template, [] if template == "custom" else roster, links)
    if topology != "graph" or links:
        raise ValueError("Graph 使用 edges 指定平级连接")
    pairs = graph_edges(roster, template, edges)
    return pairs | {(b, a) for a, b in pairs}


def tree_links(root, members, active_order, template, order, links):
    if not isinstance(order, list) or any(not isinstance(node, str) for node in order):
        raise ValueError("order 必须为会话 ID 列表")
    if not isinstance(links, list):
        raise ValueError("links 必须为绑定关系列表")
    if template == "custom":
        if order:
            raise ValueError("自定义树使用 links 指定关系")
        return validate_links(root, members, links)
    if template not in ("star", "chain"):
        raise ValueError("拓扑模板必须为 star、chain 或 custom")
    if links:
        raise ValueError("星型和链型使用 order 指定成员")
    if template == "chain" and not order:
        raise ValueError("请按从根到叶的顺序指定链型节点")
    order = order or active_order
    if order[0] != root or any(node not in members for node in order) or len(set(order)) != len(order):
        raise ValueError("order 必须从组内根节点开始，成员须属于本组且不得重复")
    parents = order[:-1] if template == "chain" else [root] * (len(order) - 1)
    return set(zip(parents, order[1:]))


def validate_links(root, members, links):
    if not isinstance(links, list):
        raise ValueError("links 必须为绑定关系列表")
    children = {}
    for link in links:
        if not isinstance(link, dict) or link.keys() != {"parent_id", "child_id"}:
            raise ValueError("每条绑定必须包含 parent_id 和 child_id")
        parent, child = link["parent_id"], link["child_id"]
        if any(not isinstance(node, str) or node not in members for node in (parent, child)):
            raise ValueError("绑定节点必须属于当前协作组")
        if child == root or child in children:
            raise ValueError("根节点不能有上级，每个子节点只能出现一次")
        children[child] = parent
    reachable = {root}
    for child in children:
        visiting = set()
        node = child
        while node not in reachable:
            if node not in children or node in visiting:
                raise ValueError("绑定必须组成一棵连到根节点的树，且不能成环")
            visiting.add(node)
            node = children[node]
        reachable.update(visiting)
    return {(parent, child) for child, parent in children.items()}
