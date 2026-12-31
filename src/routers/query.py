"""问答与 SSE 流式聊天路由（/query, /chat）。"""
from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from config import settings
from src import session_store
from src.query import ask, ask_stream
from src.runtime import ensure_book_exists, get_query_gate, safe_detail, with_heartbeat
from src.schemas import ChatRequest, QueryRequest, QueryResponse

logger = logging.getLogger("book_kg.api.query")
router = APIRouter()


@router.post("/query", response_model=QueryResponse)
async def query_endpoint(req: QueryRequest) -> QueryResponse:
    """对图谱提问，返回答案 + 引用出处（单次检索 + 可选 BM25 补强）。"""
    ensure_book_exists(req.book)
    gate = get_query_gate()
    if await gate.try_acquire() is None:
        raise HTTPException(
            status_code=503, detail="服务繁忙，请稍后重试", headers={"Retry-After": "5"}
        )
    try:
        result = await asyncio.wait_for(
            ask(
                req.question,
                book=req.book,
                mode=req.mode,
                stream=False,
                history=None,
                decompose=req.decompose,
                deep_search=req.deep_search,
            ),
            timeout=settings.query_overall_timeout,
        )
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="查询超时")
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("查询失败", e))
    finally:
        await gate.release()
    return QueryResponse(
        answer=result["answer"],
        mode=req.mode,
        references=result["references"],
        meta=result.get("meta"),
    )


@router.post("/chat")
async def chat_endpoint(req: ChatRequest):
    """流式问答（SSE）：逐 token 返回，支持多轮对话历史、排队可见化与 SAG 深度追查。"""
    ensure_book_exists(req.book)
    gate = get_query_gate()
    history = [{"role": m.role, "content": m.content} for m in req.history]
    persist = bool(req.session_id and req.user_id)
    if persist:
        logger.info(
            "chat start: session=%s user=%s book=%s mode=%s deep_search=%s",
            req.session_id, req.user_id, req.book, req.mode, req.deep_search,
        )

    async def event_stream():
        ahead = await gate.try_acquire()
        if ahead is None:
            yield f"data: {json.dumps({'type': 'error', 'content': '服务繁忙，请稍后重试'}, ensure_ascii=False)}\n\n"
            return

        answer = ""
        refs: list = []
        meta: dict | None = None
        if persist:
            try:
                await session_store.append_message(
                    req.session_id, req.user_id, "user", req.question,
                )
            except Exception:
                logger.exception("persist user message failed: session=%s", req.session_id)
        try:
            if ahead > 0:
                yield f"data: {json.dumps({'type': 'queue', 'ahead': ahead}, ensure_ascii=False)}\n\n"
            async for evt in with_heartbeat(
                ask_stream(
                    req.question,
                    book=req.book,
                    mode=req.mode,
                    history=history,
                    decompose=req.decompose,
                    deep_search=req.deep_search,
                ),
                interval=settings.stream_heartbeat_interval,
            ):
                evt_type = evt.get("type")
                if evt_type == "references":
                    refs = evt.get("content", []) or []
                elif evt_type == "token":
                    answer += evt.get("content", "")
                elif evt_type == "refuse":
                    answer = evt.get("content", "") or ""
                elif evt_type == "meta":
                    meta = evt.get("content") if isinstance(evt.get("content"), dict) else None
                yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
            done_evt: dict = {"type": "done"}
            if meta is not None:
                done_evt["meta"] = meta
            yield f"data: {json.dumps(done_evt, ensure_ascii=False)}\n\n"
            if persist and answer:
                try:
                    await session_store.append_message(
                        req.session_id, req.user_id, "assistant", answer, refs=refs,
                    )
                    logger.info(
                        "chat done: session=%s user=%s answer_chars=%d",
                        req.session_id, req.user_id, len(answer),
                    )
                except Exception:
                    logger.exception("persist assistant message failed: session=%s", req.session_id)
        except Exception as e:
            logger.exception("chat 流式异常: %r", e)
            yield f"data: {json.dumps({'type': 'error', 'content': '答复服务暂不可用'}, ensure_ascii=False)}\n\n"
        finally:
            await gate.release()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
