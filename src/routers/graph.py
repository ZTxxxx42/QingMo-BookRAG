"""图谱可视化、统计与只读 Cypher 路由（全异步 Neo4j 驱动 + 强制 READ 事务）。"""
from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException

from src.graph_view import get_subgraph, get_top_entities
from src.query import cypher_query_async, graph_stats_async
from src.runtime import ensure_book_exists, safe_detail
from src.schemas import (
    CypherRequest,
    GraphRequest,
    StatsResponse,
    TopEntitiesRequest,
    validate_book,
)

router = APIRouter()

# 防御纵深：在进入 Neo4j READ 事务前先快速拦截显式写关键字
_CYPHER_WRITE_RE = re.compile(
    r"\b(DELETE|DETACH|CREATE|MERGE|SET|REMOVE|DROP|LOAD\s+CSV|FOREACH)\b",
    re.IGNORECASE,
)


def _assert_read_only_cypher(cypher: str) -> None:
    stripped = cypher.strip()
    if not stripped.lower().startswith(("match", "return", "with", "call", "unwind", "optional")):
        raise HTTPException(status_code=400, detail="仅允许只读查询（MATCH/RETURN/WITH/CALL/UNWIND）")
    if _CYPHER_WRITE_RE.search(stripped):
        raise HTTPException(status_code=400, detail="禁止包含写操作关键字（DELETE/SET/CREATE/MERGE/REMOVE/DROP）")


@router.get("/stats", response_model=StatsResponse)
async def stats_endpoint(book: str | None = None) -> StatsResponse:
    """查看图谱统计（异步）。"""
    if book:
        try:
            validate_book(book)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        ensure_book_exists(book)
    try:
        info = await graph_stats_async(book=book)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("统计失败", e))
    return StatsResponse(**info)


@router.post("/graph")
async def graph_endpoint(req: GraphRequest) -> dict:
    """返回某实体周围的关系子图（nodes + edges），供前端可视化。"""
    ensure_book_exists(req.book)
    try:
        return await get_subgraph(req.entity, book=req.book, depth=req.depth, limit=req.limit)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("子图查询失败", e))


@router.post("/graph/top")
async def graph_top_endpoint(req: TopEntitiesRequest) -> dict:
    """返回度数最高的实体，用于初始展示。"""
    ensure_book_exists(req.book)
    try:
        return await get_top_entities(book=req.book, limit=req.limit)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("查询失败", e))


@router.post("/cypher")
async def cypher_endpoint(req: CypherRequest) -> dict:
    """直接执行 Cypher 查询（双重防护：关键字预检 + Neo4j 驱动层强制 READ 事务）。"""
    _assert_read_only_cypher(req.cypher)
    try:
        rows = await cypher_query_async(req.cypher)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("Cypher 执行失败", e))
    return {"rows": rows[: req.limit], "total": len(rows)}
