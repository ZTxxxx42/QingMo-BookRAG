"""SQLite 统一持久化层（WAL 模式，零外部依赖）。

统一管理应用状态数据：
- ``sessions``：用户聊天会话元数据
- ``messages``：会话消息列表（带外键级联删除）
- ``ingest_tasks``：异步导入 / 刷新 / upsert 任务状态（重启不丢失）

数据库文件默认落在 ``settings.session_dir / "app_state.db"``，
便于与现有 ``session_dir`` 测试夹具及 Docker 卷挂载保持完全一致。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from config import settings

DB_FILENAME = "app_state.db"

_initialized_dbs: set[Path] = set()
_init_lock = threading.Lock()

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    book TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'hybrid',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user_updated
    ON sessions(user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    refs_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_messages_session_id
    ON messages(session_id, id ASC);

CREATE TABLE IF NOT EXISTS ingest_tasks (
    task_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    kind TEXT NOT NULL,
    file TEXT NOT NULL,
    result_json TEXT,
    error TEXT,
    started_at REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_ingest_tasks_status_finished
    ON ingest_tasks(status, finished_at);
"""


def db_path() -> Path:
    """当前 SQLite 数据库文件路径（动态读取 settings.session_dir）。"""
    settings.session_dir.mkdir(parents=True, exist_ok=True)
    return settings.session_dir / DB_FILENAME


def _connect_with_path() -> tuple[Path, sqlite3.Connection, bool]:
    path = db_path()
    resolved = path.resolve()
    existed = resolved.exists() and resolved.stat().st_size > 0
    conn = sqlite3.connect(str(resolved), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return resolved, conn, existed


def _connect() -> sqlite3.Connection:
    return _connect_with_path()[1]


def init_db() -> None:
    """初始化表结构（幂等，显式调用时始终确保当前 db_path 建表）。"""
    resolved, conn, _ = _connect_with_path()
    try:
        with _init_lock:
            conn.executescript(_SCHEMA_SQL)
            _initialized_dbs.add(resolved)
    finally:
        conn.close()


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    """确保表结构存在（每个唯一数据库路径仅执行一次 DDL）并返回事务连接上下文。"""
    resolved, conn, existed = _connect_with_path()
    try:
        if not existed or resolved not in _initialized_dbs:
            with _init_lock:
                if not existed or resolved not in _initialized_dbs:
                    conn.executescript(_SCHEMA_SQL)
                    _initialized_dbs.add(resolved)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
