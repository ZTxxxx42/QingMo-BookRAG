"""全局复用的 Neo4j 异步驱动管理与强制只读查询层。

- 进程级复用 ``AsyncGraphDatabase.driver``，消除每次请求建连/断连开销；
- 所有对外 Cypher / 统计 / 子图查询强制走 ``session.execute_read``（READ 事务模式），
  从数据库驱动层彻底阻断 ``CREATE / DELETE / SET / MERGE`` 等写操作；
- 内部维护操作（如 ``delete_document``）显式调用 ``run_write_cypher``。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from config import settings

logger = logging.getLogger("book_kg.neo4j")

_async_driver: Any = None
_driver_lock = asyncio.Lock()


async def get_async_driver() -> Any:
    """获取进程级复用的 Neo4j 异步驱动单例。"""
    global _async_driver
    if _async_driver is None:
        async with _driver_lock:
            if _async_driver is None:
                from neo4j import AsyncGraphDatabase

                _async_driver = AsyncGraphDatabase.driver(
                    settings.neo4j_uri,
                    auth=(settings.neo4j_username, settings.neo4j_password),
                )
                logger.info("Neo4j 异步驱动已初始化: %s", settings.neo4j_uri)
    return _async_driver


async def close_async_driver() -> None:
    """应用关闭时释放 Neo4j 异步连接池。"""
    global _async_driver
    async with _driver_lock:
        if _async_driver is not None:
            try:
                await _async_driver.close()
            except Exception as e:
                logger.warning("关闭 Neo4j 异步驱动异常: %r", e)
            _async_driver = None


async def run_read_cypher(cypher: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """在强制 READ 事务模式中执行 Cypher 查询。

    Neo4j 服务端会在只读事务内直接拒绝任何写操作（DETACH DELETE / SET / CREATE / MERGE 等）。
    """
    driver = await get_async_driver()

    async def _tx_work(tx):
        result = await tx.run(cypher, **(params or {}))
        return await result.data()

    async with driver.session() as session:
        return await session.execute_read(_tx_work)


async def run_write_cypher(cypher: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """在显式 WRITE 事务中执行 Cypher（仅供内部维护逻辑使用，禁止暴露给 /cypher）。"""
    driver = await get_async_driver()

    async def _tx_work(tx):
        result = await tx.run(cypher, **(params or {}))
        return await result.data()

    async with driver.session() as session:
        return await session.execute_write(_tx_work)


def run_read_cypher_sync(cypher: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """同步只读 Cypher 封装（供 CLI 兼容调用），同样强制走 READ 事务。"""
    from neo4j import GraphDatabase

    driver = GraphDatabase.driver(
        settings.neo4j_uri,
        auth=(settings.neo4j_username, settings.neo4j_password),
    )
    try:
        with driver.session() as session:
            return session.execute_read(
                lambda tx: [r.data() for r in tx.run(cypher, **(params or {}))]
            )
    finally:
        driver.close()
