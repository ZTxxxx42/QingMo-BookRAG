"""可观测性基础设施：请求级 Request-ID 透传、日志过滤与最近查询轨迹环形缓冲。"""
from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from collections import deque
from contextvars import ContextVar
from typing import Any

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

_TRACE_MAXLEN = 200
_trace_buffer: deque[dict[str, Any]] = deque(maxlen=_TRACE_MAXLEN)
_trace_lock = threading.Lock()


class RequestIdMiddleware:
    """纯 ASGI 中间件：生成或透传 ``X-Request-ID`` 并设置 ``request_id_var``。

    采用纯 ASGI 实现（非 BaseHTTPMiddleware），确保 SSE ``StreamingResponse`` 零缓冲。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        incoming = (headers.get("x-request-id") or "").strip()
        if incoming and len(incoming) <= 64 and _SAFE_REQUEST_ID_RE.match(incoming):
            req_id = incoming
        else:
            req_id = uuid.uuid4().hex[:12]

        token = request_id_var.set(req_id)

        async def _send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                mutable = MutableHeaders(scope=message)
                mutable["X-Request-ID"] = req_id
            await send(message)

        try:
            await self.app(scope, receive, _send_with_request_id)
        finally:
            request_id_var.reset(token)


class RequestIdFilter(logging.Filter):
    """日志过滤器：为每条 LogRecord 注入 ``request_id`` 属性。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


def record_query_trace(trace: dict[str, Any]) -> dict[str, Any]:
    """将单次查询轨迹写入内存环形缓冲（最多保留 200 条）。"""
    entry = dict(trace)
    entry.setdefault("request_id", request_id_var.get())
    entry.setdefault("ts", round(time.time(), 3))
    with _trace_lock:
        _trace_buffer.append(entry)
    return entry


def get_recent_traces(limit: int = 50) -> list[dict[str, Any]]:
    """按时间倒序（最新在前）返回最近 ``limit`` 条查询轨迹。"""
    n = max(1, min(int(limit), _TRACE_MAXLEN))
    with _trace_lock:
        items = list(_trace_buffer)
    items.reverse()
    return items[:n]
