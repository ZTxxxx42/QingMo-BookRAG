"""FastAPI 应用装配入口（保留 ``from src.api import app`` 向后兼容）。"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from config import settings
from src import db, task_store
from src.logging_config import setup_logging
from src.neo4j_client import close_async_driver
from src.observability import RequestIdMiddleware
from src.rag_pool import get_pool, shutdown_pool
from src.routers import config as config_router
from src.routers import documents as documents_router
from src.routers import graph as graph_router
from src.routers import query as query_router
from src.routers import sessions as sessions_router
from src.runtime import task_cleanup_loop

if not logging.getLogger("book_kg").handlers:
    setup_logging(settings.log_level, settings.log_dir / "app.log")
logger = logging.getLogger("book_kg.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.ensure_dirs()
    db.init_db()
    interrupted = await task_store.mark_interrupted_tasks()
    if interrupted:
        logger.warning("启动恢复：已将 %d 条上次重启中断的导入任务标记为 failed", interrupted)

    try:
        from lightrag.kg.shared_storage import initialize_share_data

        initialize_share_data(
            workers=1,
            global_concurrency_limits={
                "llm:extract": settings.global_extract_concurrency,
                "llm:keyword": settings.global_keyword_concurrency,
                "llm:query": settings.global_query_concurrency,
                "embedding": settings.global_embedding_concurrency,
                "rerank": settings.global_rerank_concurrency,
            },
        )
        logger.info("全局并发闸已启用")
    except Exception as e:
        logger.warning("initialize_share_data 失败（并发闸未启用）: %r", e)

    await get_pool()
    cleanup_task = asyncio.create_task(task_cleanup_loop())
    try:
        yield
    finally:
        cleanup_task.cancel()
        await shutdown_pool()
        await close_async_driver()


app = FastAPI(
    title="Book → Knowledge Graph API",
    version="1.2.0",
    description="青墨书斋：基于 LightRAG + NetworkXStorage（零容器默认，可选 Memgraph / Neo4j）+ NanoVectorDB + BM25 证据补强的书籍知识图谱问答接口",
    lifespan=lifespan,
)

if settings.cors_origins:
    from fastapi.middleware.cors import CORSMiddleware

    _cors_origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials="*" not in _cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID"],
    )

# 纯 ASGI Request-ID 中间件挂载在最外层，保证全链路日志关联且不缓冲 SSE 流
app.add_middleware(RequestIdMiddleware)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@app.get("/")
async def index():
    """返回可视化主页面。"""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/settings")
async def settings_page():
    """直达一体化工作台的配置中心视图（前端按路径自动切换到设置视图）。"""
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

app.include_router(config_router.router)
app.include_router(query_router.router)
app.include_router(sessions_router.router)
app.include_router(documents_router.router)
app.include_router(graph_router.router)
