"""异步导入任务持久化存储（SQLite）。

替代进程内 ``_tasks`` 字典：
- 任务记录写入 ``ingest_tasks`` 表，服务重启后可追溯历史任务状态；
- 启动时自动将上次异常中断遗留的 ``running`` 任务标记为 ``failed``；
- 支持按 TTL 定期清理过期已完成/失败记录。
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from src.db import get_conn

_task_lock = asyncio.Lock()


def _row_to_dict(row: Any) -> dict[str, Any]:
    result = json.loads(row["result_json"]) if row["result_json"] else None
    return {
        "task_id": row["task_id"],
        "status": row["status"],
        "kind": row["kind"],
        "file": row["file"],
        "result": result,
        "error": row["error"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }


def _create_sync(task_id: str, kind: str, file_path: str, started_at: float) -> dict[str, Any]:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO ingest_tasks (task_id, status, kind, file, result_json, error, started_at, finished_at)
            VALUES (?, 'running', ?, ?, NULL, NULL, ?, NULL)
            """,
            (task_id, kind, file_path, started_at),
        )
    return {
        "task_id": task_id,
        "status": "running",
        "kind": kind,
        "file": file_path,
        "result": None,
        "error": None,
        "started_at": started_at,
        "finished_at": None,
    }


def _update_sync(
    task_id: str,
    status: str,
    result: Any = None,
    error: str | None = None,
    finished_at: float | None = None,
) -> None:
    result_json = json.dumps(result, ensure_ascii=False) if result is not None else None
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE ingest_tasks
               SET status = ?, result_json = ?, error = ?, finished_at = ?
             WHERE task_id = ?
            """,
            (status, result_json, error, finished_at, task_id),
        )


def _get_sync(task_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM ingest_tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
    return _row_to_dict(row) if row else None


def _list_sync(limit: int = 50) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM ingest_tasks ORDER BY started_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def _mark_interrupted_sync() -> int:
    now = time.time()
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE ingest_tasks
               SET status = 'failed',
                   error = '服务重启，后台任务已中断',
                   finished_at = ?
             WHERE status = 'running'
            """,
            (now,),
        )
        return cur.rowcount


def _cleanup_expired_sync(ttl_seconds: float) -> int:
    cutoff = time.time() - ttl_seconds
    with get_conn() as conn:
        cur = conn.execute(
            """
            DELETE FROM ingest_tasks
             WHERE status IN ('done', 'failed')
               AND finished_at IS NOT NULL
               AND finished_at < ?
            """,
            (cutoff,),
        )
        return cur.rowcount


async def create_task(task_id: str, kind: str, file_path: str) -> dict[str, Any]:
    async with _task_lock:
        return await asyncio.to_thread(_create_sync, task_id, kind, file_path, time.time())


async def finish_task(task_id: str, result: Any) -> None:
    async with _task_lock:
        await asyncio.to_thread(_update_sync, task_id, "done", result, None, time.time())


async def fail_task(task_id: str, error: str) -> None:
    async with _task_lock:
        await asyncio.to_thread(_update_sync, task_id, "failed", None, error, time.time())


async def get_task(task_id: str) -> dict[str, Any] | None:
    return await asyncio.to_thread(_get_sync, task_id)


async def list_tasks(limit: int = 50) -> list[dict[str, Any]]:
    return await asyncio.to_thread(_list_sync, limit)


async def mark_interrupted_tasks() -> int:
    async with _task_lock:
        return await asyncio.to_thread(_mark_interrupted_sync)


async def cleanup_expired_tasks(ttl_seconds: float) -> int:
    async with _task_lock:
        return await asyncio.to_thread(_cleanup_expired_sync, ttl_seconds)
