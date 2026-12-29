"""会话持久化存储（SQLite WAL 模式）。

相比早期 JSON 文件 + index.json 方案：
- 消除每次追加消息时的全量索引重写；
- 内置 ``session_id`` 白名单校验，彻底阻断路径穿越与非法 ID；
- 外键级联删除，保证 sessions 与 messages 事务一致性；
- 保持既有函数签名与返回结构 100% 兼容。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import datetime, timezone

from config import settings
from src.db import get_conn

logger = logging.getLogger("book_kg.session")

# 写操作串行化锁（保留模块级 _lock 供测试夹具重置）
_lock = asyncio.Lock()

# session_id 严格白名单：仅允许字母、数字、下划线、连字符，长度 1..64
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def validate_session_id(session_id: str) -> str:
    """校验 session_id 格式，防路径穿越或注入。非法时抛出 ValueError。"""
    if not session_id or not _SESSION_ID_RE.match(session_id):
        raise ValueError("session_id 格式非法")
    return session_id


def _now_iso() -> str:
    """当前 UTC 时间 ISO8601 字符串（带时区）。"""
    return datetime.now(timezone.utc).isoformat()


def _create_session_sync(user_id: str, book: str, mode: str, title: str | None) -> dict:
    sid = uuid.uuid4().hex
    now = _now_iso()
    t = title or ""
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO sessions (id, user_id, title, book, mode, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (sid, user_id, t, book, mode, now, now),
        )
    return {
        "id": sid,
        "user_id": user_id,
        "title": t,
        "book": book,
        "mode": mode,
        "created_at": now,
        "updated_at": now,
        "messages": [],
    }


def _list_sessions_sync(user_id: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, user_id, title, book, mode, created_at, updated_at
              FROM sessions
             WHERE user_id = ?
             ORDER BY updated_at DESC, rowid DESC
            """,
            (user_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def _get_session_sync(session_id: str, user_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT id, user_id, title, book, mode, created_at, updated_at
              FROM sessions
             WHERE id = ? AND user_id = ?
            """,
            (session_id, user_id),
        ).fetchone()
        if row is None:
            return None
        msg_rows = conn.execute(
            """
            SELECT role, content, refs_json, created_at
              FROM messages
             WHERE session_id = ?
             ORDER BY id ASC
            """,
            (session_id,),
        ).fetchall()
    session = dict(row)
    session["messages"] = [
        {
            "role": m["role"],
            "content": m["content"],
            "refs": json.loads(m["refs_json"]) if m["refs_json"] else [],
            "created_at": m["created_at"],
        }
        for m in msg_rows
    ]
    return session


def _delete_session_sync(session_id: str, user_id: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM sessions WHERE id = ? AND user_id = ?",
            (session_id, user_id),
        )
        return cur.rowcount > 0


def _append_message_sync(
    session_id: str,
    user_id: str,
    role: str,
    content: str,
    refs: list | None,
) -> dict | None:
    now = _now_iso()
    refs_json = json.dumps(refs or [], ensure_ascii=False)
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, title FROM sessions WHERE id = ? AND user_id = ?",
            (session_id, user_id),
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            """
            INSERT INTO messages (session_id, role, content, refs_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (session_id, role, content, refs_json, now),
        )
        new_title = row["title"]
        if not new_title and role == "user":
            new_title = content[: settings.session_title_length]
        conn.execute(
            "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?",
            (new_title, now, session_id),
        )
    return _get_session_sync(session_id, user_id)


async def create_session(user_id: str, book: str, mode: str, title: str | None = None) -> dict:
    """创建新会话，返回完整会话字典（含空 messages）。"""
    async with _lock:
        session = await asyncio.to_thread(_create_session_sync, user_id, book, mode, title)
    logger.info(
        "session created: id=%s user=%s book=%s mode=%s",
        session["id"], user_id, book, mode,
    )
    return session


async def list_sessions(user_id: str) -> list[dict]:
    """列出某用户的会话索引项，按 updated_at 降序。"""
    return await asyncio.to_thread(_list_sessions_sync, user_id)


async def get_session(session_id: str, user_id: str) -> dict | None:
    """读单会话完整内容；非法 ID、不存在或归属不符返回 None。"""
    try:
        validate_session_id(session_id)
    except ValueError:
        return None
    return await asyncio.to_thread(_get_session_sync, session_id, user_id)


async def delete_session(session_id: str, user_id: str) -> bool:
    """删除会话；非法 ID、不存在或归属不符返回 False。"""
    try:
        validate_session_id(session_id)
    except ValueError:
        return False
    async with _lock:
        ok = await asyncio.to_thread(_delete_session_sync, session_id, user_id)
    if ok:
        logger.info("session deleted: id=%s user=%s", session_id, user_id)
    return ok


async def append_message(
    session_id: str,
    user_id: str,
    role: str,
    content: str,
    refs: list | None = None,
) -> dict | None:
    """向会话追加一条消息，更新 updated_at 与首条标题。"""
    try:
        validate_session_id(session_id)
    except ValueError:
        return None
    async with _lock:
        session = await asyncio.to_thread(
            _append_message_sync, session_id, user_id, role, content, refs
        )
    if session is not None:
        logger.info(
            "session message appended: id=%s user=%s role=%s chars=%d",
            session_id, user_id, role, len(content),
        )
    return session
