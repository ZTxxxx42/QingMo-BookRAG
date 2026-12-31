"""API 运行时基础设施：安全非阻塞并发闸、SSE 心跳包装、持久化异步任务调度。"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from fastapi import HTTPException

from config import settings
from src import task_store
from src.graph_builder import ingest_book
from src.maintenance import _doc_status_path, refresh_document, upsert_document

logger = logging.getLogger("book_kg.runtime")


class NonBlockingGate:
    """线程/协程安全的非阻塞并发闸（替代直接读写 asyncio.Semaphore._value 私有属性）。"""

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("limit 必须 >= 1")
        self._limit = limit
        self._in_flight = 0
        self._lock = asyncio.Lock()

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @property
    def limit(self) -> int:
        return self._limit

    async def try_acquire(self) -> int | None:
        """非阻塞获取槽位；成功返回获取前已在飞的数量（ahead），已满返回 None。"""
        async with self._lock:
            if self._in_flight >= self._limit:
                return None
            ahead = self._in_flight
            self._in_flight += 1
            return ahead

    async def release(self) -> None:
        async with self._lock:
            if self._in_flight > 0:
                self._in_flight -= 1


_query_gate: NonBlockingGate | None = None
_ingest_gate: NonBlockingGate | None = None
# 仅在内存中保存正在运行的 asyncio.Task 引用防 GC；任务状态本身持久化在 SQLite
_active_task_refs: dict[str, asyncio.Task] = {}


def get_query_gate() -> NonBlockingGate:
    global _query_gate
    if _query_gate is None:
        _query_gate = NonBlockingGate(settings.max_concurrent_requests)
    return _query_gate


def get_ingest_gate() -> NonBlockingGate:
    global _ingest_gate
    if _ingest_gate is None:
        _ingest_gate = NonBlockingGate(settings.max_concurrent_ingest)
    return _ingest_gate


def ensure_book_exists(book: str) -> None:
    """book workspace 存在性预检：不存在 → 404。"""
    if not _doc_status_path(book).exists():
        raise HTTPException(status_code=404, detail=f"书籍不存在：{book}")


def safe_detail(prefix: str, e: Exception) -> str:
    """对外脱敏错误消息；完整异常堆栈写入日志。"""
    logger.exception("%s: %r", prefix, e)
    return f"{prefix}（详情见服务端日志）"


async def with_heartbeat(agen, interval: float = 15.0):
    """包装异步生成器：两条事件之间若超过 interval 秒，插入 ping 心跳。

    用后台生产者任务排空生成器并推入 queue，主循环仅对 queue.get() 计时，
    避免 wait_for 取消生成器帧。
    """
    queue: asyncio.Queue = asyncio.Queue()
    sentinel = object()

    async def _producer():
        try:
            async for evt in agen:
                await queue.put(evt)
        except Exception as e:
            await queue.put(e)
        finally:
            await queue.put(sentinel)

    task = asyncio.create_task(_producer())
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=interval)
            except asyncio.TimeoutError:
                yield {"type": "ping"}
                continue
            if item is sentinel:
                return
            if isinstance(item, Exception):
                raise item
            yield item
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except Exception:
                pass


async def submit_ingest_task(
    file_path: str, max_chunks: int | None, kind: str
) -> dict[str, Any]:
    """统一的异步 ingest/upsert/refresh 任务提交（SQLite 持久化 + 限流 + 防 GC）。"""
    gate = get_ingest_gate()
    if await gate.try_acquire() is None:
        raise HTTPException(
            status_code=503,
            detail="ingest 服务繁忙，请稍后重试",
            headers={"Retry-After": "10"},
        )

    task_id = uuid.uuid4().hex
    await task_store.create_task(task_id, kind=kind, file_path=file_path)

    async def _run() -> None:
        try:
            if kind == "ingest":
                result = await ingest_book(file_path, max_chunks=max_chunks)
            elif kind == "upsert":
                result = await upsert_document(file_path, max_chunks=max_chunks)
            elif kind == "refresh":
                result = await refresh_document(file_path, max_chunks=max_chunks)
            else:
                raise ValueError(f"unknown kind: {kind}")
            await task_store.finish_task(task_id, result)
        except Exception as e:
            logger.exception("ingest 任务 (%s) 失败: %r", kind, e)
            await task_store.fail_task(task_id, str(e))
        finally:
            _active_task_refs.pop(task_id, None)
            await gate.release()

    task = asyncio.create_task(_run())
    _active_task_refs[task_id] = task
    return {"task_id": task_id, "status": "running"}


async def reload_runtime_state() -> None:
    """配置/密钥热更新后，清理所有运行时缓存客户端与连接池，使新配置立即生效。"""
    try:
        settings.ensure_dirs()
    except Exception as e:
        logger.warning("reload_runtime_state: ensure_dirs 失败: %r", e)

    try:
        from src.query import reset_llm_caches

        reset_llm_caches()
    except Exception as e:
        logger.warning("reload_runtime_state: reset_llm_caches 失败: %r", e)

    try:
        from src.remote_models import reset_remote_clients

        await reset_remote_clients()
    except Exception as e:
        logger.warning("reload_runtime_state: reset_remote_clients 失败: %r", e)

    try:
        from src.rag_pool import get_pool

        pool = await get_pool()
        await pool.invalidate_all()
    except Exception as e:
        logger.warning("reload_runtime_state: RagPool.invalidate_all 失败: %r", e)

    try:
        from src.neo4j_client import close_async_driver

        await close_async_driver()
    except Exception as e:
        logger.warning("reload_runtime_state: close_async_driver 失败: %r", e)

    logger.info("运行时状态已热重载（LLM 缓存、远程客户端、RagPool、图数据库驱动已重置）")


async def task_cleanup_loop() -> None:
    """定期清理 SQLite 中超过 TTL 的已完成/失败任务。"""
    while True:
        try:
            await asyncio.sleep(300)
            removed = await task_store.cleanup_expired_tasks(settings.task_ttl)
            if removed:
                logger.info("已清理 %d 条过期导入任务记录", removed)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("任务 TTL 清理异常")
