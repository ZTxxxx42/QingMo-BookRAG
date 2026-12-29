"""图谱子图查询：返回指定实体周围的关系子图，供前端可视化。

基于 ``src.neo4j_client.run_read_cypher`` 异步复用全局连接池并强制 READ 事务。
"""
from __future__ import annotations

from src.neo4j_client import run_read_cypher


def _label(book: str) -> str:
    """构造 backtick 转义的 Neo4j label 片段，如 `` `alice_en.txt` ``。"""
    safe = book.replace("`", "``")
    return f"`{safe}`"


async def get_subgraph(entity_name: str, book: str, depth: int = 1, limit: int = 50) -> dict:
    """以某实体为中心，取该书 workspace 内 depth 跳的子图（异步只读）。"""
    if depth < 1 or depth > 3:
        raise ValueError("depth 取值 1-3")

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
