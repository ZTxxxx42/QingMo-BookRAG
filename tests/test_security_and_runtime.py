"""安全校验与运行时并发闸单元测试（Issue #1 & #2）。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from config import settings
from src import api
from src.runtime import NonBlockingGate
from src.schemas import validate_book
from src.session_store import validate_session_id


def test_cypher_rejects_write_queries_even_starting_with_match(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "graph_storage", "MemgraphStorage")
    client = TestClient(api.app)
    dangerous_queries = [
        "MATCH (n) DETACH DELETE n",
        "MATCH (n) SET n.hacked = true RETURN n",
        "MATCH (n) CREATE (m:Evil) RETURN m",
        "MATCH (n) MERGE (m:Evil) RETURN m",
        "MATCH (n) REMOVE n.name RETURN n",
        "DROP INDEX foo",
    ]
    for q in dangerous_queries:
        r = client.post("/cypher", json={"cypher": q})
        assert r.status_code == 400, f"未拦截危险语句: {q} -> {r.status_code}"


def test_cypher_allows_readonly_query_via_async_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "graph_storage", "MemgraphStorage")
    captured = {}

    async def fake_read(cypher: str, book: str | None = None):
        captured["cypher"] = cypher
        return [{"c": 42}]

    monkeypatch.setattr("src.routers.graph.cypher_query_async", fake_read)
    client = TestClient(api.app)
    r = client.post("/cypher", json={"cypher": "MATCH (n) RETURN count(n) AS c"})
    assert r.status_code == 200
    assert r.json() == {"rows": [{"c": 42}], "total": 1}
    assert captured["cypher"].startswith("MATCH")


def test_validate_book_and_session_id() -> None:
    assert validate_book("三体_2026.pdf") == "三体_2026.pdf"
    for bad in ("", "../a.txt", "a/b.txt", "a\\b.txt", "book; DROP"):
        with pytest.raises(ValueError):
            validate_book(bad)

    assert validate_session_id("abc123_def-456") == "abc123_def-456"
    for bad in ("", "../x", "a/b", "a.json", "has space"):
        with pytest.raises(ValueError):
            validate_session_id(bad)


async def test_non_blocking_gate_limits_and_releases() -> None:
    gate = NonBlockingGate(limit=2)
    assert await gate.try_acquire() == 0
    assert await gate.try_acquire() == 1
    # 已满立即返回 None
    assert await gate.try_acquire() is None
    assert gate.in_flight == 2

    await gate.release()
    assert gate.in_flight == 1
    assert await gate.try_acquire() == 1
    await gate.release()
    await gate.release()
    assert gate.in_flight == 0
