"""图谱子图查询：返回指定实体周围的关系子图，供前端可视化。

支持双存储后端：
- ``NetworkXStorage``（默认零容器模式）：异步线程池读取 workspace 下的
  ``graph_chunk_entity_relation.graphml``，无需外部图库。
- ``MemgraphStorage`` / ``Neo4JStorage``：基于 ``src.neo4j_client.run_read_cypher``
  异步复用全局连接池并强制 READ 事务。
"""
from __future__ import annotations

import asyncio
from collections import deque
from pathlib import Path
from typing import Any

from config import settings
from src.neo4j_client import run_read_cypher

_GRAPHML_FILENAME = "graph_chunk_entity_relation.graphml"


def _label(book: str) -> str:
    """构造 backtick 转义的 Neo4j label 片段，如 `` `alice_en.txt` ``。"""
    safe = book.replace("`", "``")
    return f"`{safe}`"


def _clean_str(val: Any) -> str:
    """剥离 LightRAG GraphML 节点/属性值可能带有的首尾双引号。"""
    if val is None:
        return ""
    s = str(val).strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1].strip()
    return s


def _parse_weight(val: Any) -> float | int:
    if val is None or val == "":
        return 1
    try:
        w = float(val)
        return int(w) if w.is_integer() else w
    except (ValueError, TypeError):
        return 1


def _graphml_path(book: str) -> Path:
    return settings.working_dir / book / _GRAPHML_FILENAME


def _nx_get_subgraph_sync(entity_name: str, book: str, depth: int, limit: int) -> dict:
    import networkx as nx

    path = _graphml_path(book)
    if not path.exists() or not path.is_file():
        return {"nodes": [], "edges": [], "center": entity_name}

    g = nx.read_graphml(path)
    if g.number_of_nodes() == 0:
        return {"nodes": [], "edges": [], "center": entity_name}

    clean_map = {raw_id: _clean_str(raw_id) for raw_id in g.nodes()}
    needle = entity_name.strip().lower()
    seeds = [raw_id for raw_id, cid in clean_map.items() if needle in cid.lower()]
    if not seeds:
        return {"nodes": [], "edges": [], "center": entity_name}

    visited: list[Any] = []
    visited_set: set[Any] = set()
    queue: deque[tuple[Any, int]] = deque()
    for s in seeds:
        if s not in visited_set:
            if len(visited) >= limit:
                break
            visited_set.add(s)
            visited.append(s)
            queue.append((s, 0))

    is_directed = g.is_directed()
    while queue and len(visited) < limit:
        curr, dist = queue.popleft()
        if dist >= depth:
            continue
        nbrs = (
            list(g.successors(curr)) + list(g.predecessors(curr))
            if is_directed
            else list(g.neighbors(curr))
        )
        for nb in nbrs:
            if nb not in visited_set:
                if len(visited) >= limit:
                    break
                visited_set.add(nb)
                visited.append(nb)
                queue.append((nb, dist + 1))

    nodes: list[dict] = []
    seen_cids: set[str] = set()
    for raw_id in visited:
        nid = clean_map[raw_id]
        if not nid or nid in seen_cids:
            continue
        seen_cids.add(nid)
        ndata = g.nodes[raw_id]
        etype = _clean_str(ndata.get("entity_type") or ndata.get("type") or "")
        desc = _clean_str(ndata.get("description") or "")
        nodes.append({
            "id": nid,
            "name": nid,
            "label": etype or "ENTITY",
            "description": desc,
            "degree": 0,
        })

    sub = g.subgraph(visited)
    edges: list[dict] = []
    seen_edges: set[str] = set()
    for u, v, edata in sub.edges(data=True):
        src = clean_map[u]
        tgt = clean_map[v]
        if src not in seen_cids or tgt not in seen_cids:
            continue
        rel_type = _clean_str(
            edata.get("type")
            or edata.get("relation_type")
            or edata.get("keywords")
            or "RELATED"
        ) or "RELATED"
        key = f"{src}->{tgt}->{rel_type}"
        if key in seen_edges:
            continue
        seen_edges.add(key)
        edges.append({
            "source": src,
            "target": tgt,
            "type": rel_type,
            "description": _clean_str(edata.get("description") or ""),
            "weight": _parse_weight(edata.get("weight")),
        })

    deg = {n["id"]: 0 for n in nodes}
    for e in edges:
        deg[e["source"]] = deg.get(e["source"], 0) + 1
        deg[e["target"]] = deg.get(e["target"], 0) + 1
    for n in nodes:
        n["degree"] = deg.get(n["id"], 0)

    return {"nodes": nodes, "edges": edges, "center": entity_name}


def _nx_get_top_entities_sync(book: str, limit: int) -> dict:
    import networkx as nx

    path = _graphml_path(book)
    if not path.exists() or not path.is_file():
        return {"nodes": [], "edges": []}

    g = nx.read_graphml(path)
    if g.number_of_nodes() == 0:
        return {"nodes": [], "edges": []}

    ranked = sorted(
        ((raw_id, int(g.degree(raw_id))) for raw_id in g.nodes()),
        key=lambda item: (-item[1], _clean_str(item[0])),
    )

    nodes: list[dict] = []
    seen_cids: set[str] = set()
    for raw_id, deg in ranked:
        if len(nodes) >= limit:
            break
        nid = _clean_str(raw_id)
        if not nid or nid in seen_cids:
            continue
        seen_cids.add(nid)
        ndata = g.nodes[raw_id]
        etype = _clean_str(ndata.get("entity_type") or ndata.get("type") or "")
        desc = _clean_str(ndata.get("description") or "")
        nodes.append({
            "id": nid,
            "name": nid,
            "label": etype or "ENTITY",
            "description": desc,
            "degree": deg,
        })

    return {"nodes": nodes, "edges": []}


async def get_subgraph(entity_name: str, book: str, depth: int = 1, limit: int = 50) -> dict:
    """以某实体为中心，取该书 workspace 内 depth 跳的子图（异步只读）。"""
    if depth < 1 or depth > 3:
        raise ValueError("depth 取值 1-3")

    if settings.graph_storage == "NetworkXStorage":
        return await asyncio.to_thread(_nx_get_subgraph_sync, entity_name, book, depth, limit)

    lbl = _label(book)

    node_rows = await run_read_cypher(
        f"""
        MATCH p = (n:{lbl})-[r*1..{depth}]-(m)
        WHERE toLower(n.entity_id) CONTAINS toLower($name)
        UNWIND nodes(p) AS node
        WITH DISTINCT node
        RETURN node.entity_id AS id,
               node.entity_type AS type,
               coalesce(node.description, '') AS description
        LIMIT $limit
        """,
        {"name": entity_name, "limit": limit},
    )

    if not node_rows:
        return {"nodes": [], "edges": [], "center": entity_name}

    node_ids = {r["id"] for r in node_rows}
    nodes = [
        {
            "id": r["id"],
            "name": r["id"],
            "label": (r.get("type") or "ENTITY"),
            "description": r.get("description", ""),
            "degree": 0,
        }
        for r in node_rows
    ]

    edge_rows = await run_read_cypher(
        f"""
        MATCH p = (n:{lbl})-[r*1..{depth}]-(m)
        WHERE toLower(n.entity_id) CONTAINS toLower($name)
        UNWIND relationships(p) AS rel
        WITH DISTINCT rel
        RETURN startNode(rel).entity_id AS src,
               endNode(rel).entity_id AS tgt,
               type(rel) AS type,
               coalesce(rel.description, '') AS description,
               coalesce(rel.weight, 1) AS weight
        """,
        {"name": entity_name},
    )

    edges = []
    seen = set()
    for r in edge_rows:
        src, tgt = r["src"], r["tgt"]
        if src not in node_ids or tgt not in node_ids:
            continue
        key = f"{src}->{tgt}->{r['type']}"
        if key in seen:
            continue
        seen.add(key)
        edges.append({
            "source": src,
            "target": tgt,
            "type": r["type"],
            "description": r["description"],
            "weight": r["weight"],
        })

    deg = {n["id"]: 0 for n in nodes}
    for e in edges:
        deg[e["source"]] = deg.get(e["source"], 0) + 1
        deg[e["target"]] = deg.get(e["target"], 0) + 1
    for n in nodes:
        n["degree"] = deg.get(n["id"], 0)

    return {"nodes": nodes, "edges": edges, "center": entity_name}


async def get_top_entities(book: str, limit: int = 30) -> dict:
    """返回该书 workspace 内度数最高的实体，用于初始展示（异步只读）。"""
    if settings.graph_storage == "NetworkXStorage":
        return await asyncio.to_thread(_nx_get_top_entities_sync, book, limit)

    lbl = _label(book)
    rows = await run_read_cypher(
        f"""
        MATCH (n:{lbl})-[r]-()
        WITH n, count(r) AS degree
        ORDER BY degree DESC
        LIMIT $limit
        RETURN n.entity_id AS name, n.entity_type AS label, degree,
               coalesce(n.description, '') AS description
        """,
        {"limit": limit},
    )
    nodes = [
        {
            "id": r["name"],
            "name": r["name"],
            "label": (r.get("label") or "ENTITY"),
            "degree": r["degree"],
            "description": r.get("description", ""),
        }
        for r in rows
        if r.get("name")
    ]
    return {"nodes": nodes, "edges": []}
