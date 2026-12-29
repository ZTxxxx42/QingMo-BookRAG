"""会话管理路由（/sessions）。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from src import session_store
from src.runtime import safe_detail
from src.schemas import SessionCreateRequest

router = APIRouter()


@router.post("/sessions", status_code=201)
async def create_session_endpoint(req: SessionCreateRequest) -> dict:
    """创建新的聊天会话。"""
    try:
        return await session_store.create_session(
            user_id=req.user_id, book=req.book, mode=req.mode, title=req.title,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("创建会话失败", e))


@router.get("/sessions")
async def list_sessions_endpoint(user_id: str) -> list[dict]:
    """列出某用户的会话（不含消息），按 updated_at 降序。"""
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id 必填")
    try:
        return await session_store.list_sessions(user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("查询会话列表失败", e))


@router.get("/sessions/{session_id}")
async def get_session_endpoint(session_id: str, user_id: str) -> dict:
    """取单会话完整内容（含消息）。非法 ID、不存在或越权返回 404。"""
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id 必填")
    try:
        session = await session_store.get_session(session_id, user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("查询会话失败", e))
    if session is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return session


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session_endpoint(session_id: str, user_id: str):
    """删除会话。非法 ID、不存在或越权返回 404。"""
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id 必填")
    try:
        ok = await session_store.delete_session(session_id, user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("删除会话失败", e))
    if not ok:
        raise HTTPException(status_code=404, detail="会话不存在")
