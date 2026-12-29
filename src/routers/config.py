"""健康检查与配置管理路由（/health, /config）。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from config import get_config_snapshot, save_config_updates
from src.runtime import safe_detail

router = APIRouter()


@router.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@router.get("/config")
async def config_endpoint() -> dict:
    """返回分组配置快照（敏感字段 *** 只读）。改动需重启生效。"""
    return get_config_snapshot()


@router.put("/config")
async def update_config_endpoint(updates: dict) -> dict:
    """更新非敏感配置字段并写回 config.yaml。敏感字段忽略，返回 needs_restart=true。"""
    if not isinstance(updates, dict) or not updates:
        raise HTTPException(status_code=422, detail="请求体需为非空 JSON 对象")
    try:
        return save_config_updates(updates)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("配置保存失败", e))
