"""LightRAG + Neo4j + Qdrant 集成：构建知识图谱（适配 LightRAG 1.5.x）。

检索链路：文本分块(重叠)→SiliconFlow bge-m3 向量化→Qdrant 存储；查询时
LightRAG hybrid（向量+图+关键词三路融合）→ SiliconFlow bge-reranker 重排。

LLM 按角色分流（LightRAG role_llm_configs）：
- extract / keyword（实体抽取、关键词抽取）→ 远程 GLM-4.7（重活，不占本地 GPU）。
- query（最终答复生成）→ 本地 Ollama Qwen2.5-7B-Instruct（短答复流式，不持续满载）。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncIterator

from openai import AsyncOpenAI

from config import settings, sync_process_env_from_settings
from src.loader import load_book_sections, split_sections_into_chunks

logger = logging.getLogger("book_kg.graph_builder")


def _make_llm_func(
    api_key: str,
    base_url: str | None,
    model: str,
    streaming_enabled: bool,
    timeout: float = 60.0,
    first_token_timeout: float = 60.0,
    rate_limit_retries: int = 4,
    connection_retries: int = 3,
):
    """构造通用 LightRAG LLM callable（OpenAI 兼容端点）。

    支持流式：当 kwargs 含 stream=True 时返回 async generator 逐 token yield，
    让 LightRAG 的 aquery(stream=True) 判定 is_streaming=True、真正流式输出。
    非流式分支（实体抽取等）返回完整字符串。

    鲁棒性：
    - tenacity 重试 RateLimitError(429, 6 次) + 连接/超时错误(3 次)，指数退避 2-60s。
    - 显式 ``timeout`` 防请求永久挂起。
    - 非流式空响应抛 ``EmptyLLMResponseError``，不静默成功。
    - 流式首 token 超时（``first_token_timeout``）防 Ollama 卡死不 yield。
    """
    import asyncio

    from openai import (
        APIConnectionError,
        APITimeoutError,
        RateLimitError,
    )
    from tenacity import (
        retry,
        retry_if_exception_type,
        wait_exponential,
    )

    from src.errors import EmptyLLMResponseError

    client = AsyncOpenAI(
        api_key=api_key or "token-abc", base_url=base_url, timeout=timeout
    )

    def _stop_by_type(retry_state):
        """429 重试 rate_limit_retries 次，连接/超时错误重试 connection_retries 次。"""
        exc = retry_state.outcome.exception()
        n = retry_state.attempt_number
        if isinstance(exc, RateLimitError):
            return n >= rate_limit_retries
        return n >= connection_retries

    @retry(
        retry=retry_if_exception_type(
            (RateLimitError, APIConnectionError, APITimeoutError, asyncio.TimeoutError)
        ),
        stop=_stop_by_type,
        wait=wait_exponential(multiplier=2, min=2, max=60),
        reraise=True,
    )
    async def llm_model_func(
        prompt: str,
        system_prompt: str | None = None,
        history_messages: list[dict] | None = None,
        **kwargs: Any,
    ):
        messages: list[dict] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        if history_messages:
            messages.extend(history_messages)
        messages.append({"role": "user", "content": prompt})

        stream = bool(kwargs.get("stream", False))
        create_kwargs = {
            k: v for k, v in kwargs.items()
            if k in {"temperature", "top_p", "max_tokens", "stream"}
        }
        create_kwargs["stream"] = stream

        if stream and streaming_enabled:
            # 流式：返回 async generator（LightRAG 会 async for 消费）
            return _stream_completion(
                client, model, messages, create_kwargs, first_token_timeout
            )

        # 非流式：返回完整字符串（实体抽取走这里）
        resp = await client.chat.completions.create(
            model=model, messages=messages, **create_kwargs
        )
        content = resp.choices[0].message.content
        if not content:
            raise EmptyLLMResponseError(f"{model} 返回空响应")
        return content

    return llm_model_func


async def _stream_completion(
    client: AsyncOpenAI,
    model: str,
    messages: list[dict],
    create_kwargs: dict,
    first_token_timeout: float = 60.0,
) -> AsyncIterator[str]:
    """流式生成器：逐 delta yield 文本片。

    首 token 超时：若 ``first_token_timeout`` 秒内未 yield 任何内容，抛
    ``asyncio.TimeoutError``（被上层重试/兜底捕获），防 Ollama 卡死。
    """
    import asyncio

    resp = await client.chat.completions.create(
        model=model, messages=messages, **create_kwargs
    )

    async def _first_token():
        async for delta in resp:
            if not delta.choices:
                continue
            content = delta.choices[0].delta.content
            if content:
                return content, delta
        return None, None

    # 等 首 token（或流结束）
    first_content, _ = await asyncio.wait_for(_first_token(), timeout=first_token_timeout)
    if first_content:
        yield first_content
    async for delta in resp:
        if not delta.choices:
            continue
        content = delta.choices[0].delta.content
        if content:
            yield content


def _make_glm_func():
    """抽取 / 关键词角色 LLM：远程 GLM-4.7。"""
    return _make_llm_func(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        model=settings.llm_model,
        streaming_enabled=settings.llm_streaming,
        timeout=settings.llm_timeout,
        first_token_timeout=settings.stream_first_token_timeout,
        rate_limit_retries=settings.llm_rate_limit_retries,
        connection_retries=settings.llm_connection_retries,
    )


def _make_qwen_func():
    """答复角色 LLM：本地 Ollama Qwen。"""
    return _make_llm_func(
        api_key=settings.query_llm_api_key,
        base_url=settings.query_llm_base_url,
        model=settings.query_llm_model,
        streaming_enabled=settings.query_llm_streaming,
        timeout=settings.query_llm_timeout,
        first_token_timeout=settings.stream_first_token_timeout,
        rate_limit_retries=settings.llm_rate_limit_retries,
        connection_retries=settings.llm_connection_retries,
    )


def _build_rag(workspace: str = ""):
    """构造已配置图谱 + 向量 + SiliconFlow embed/rerank + 双 LLM 的 LightRAG 实例。

    ``workspace`` 给定时，该实例的所有存储（图/向量/KV）都隔离在该 workspace：
    Memgraph/Neo4j 节点 label = workspace、向量库命名空间 = workspace、
    KV 落 working_dir/<workspace>/。每本书用各自 basename 作 workspace → 独立图谱。
    """
    from lightrag.llm_roles import RoleLLMConfig

    # 每次构建前从当前 settings 强制同步环境变量，确保配置热更新立即生效
    sync_process_env_from_settings()

    from lightrag import LightRAG

    from src.remote_models import make_embedding_func, make_reranker_func

    settings.ensure_dirs()

    return LightRAG(
        working_dir=str(settings.working_dir),
        workspace=workspace,                       # 每书独立 workspace = 独立图谱
        llm_model_func=_make_glm_func(),          # base = 抽取/关键词模型
        llm_model_name=settings.llm_model,
        embedding_func=make_embedding_func(),
        graph_storage=settings.graph_storage,      # 可切换 MemgraphStorage / Neo4JStorage
        vector_storage=settings.vector_storage,    # 可切换 NanoVectorDBStorage / QdrantVectorDBStorage
        rerank_model_func=make_reranker_func(),
        chunk_token_size=settings.chunk_size,
        chunk_overlap_token_size=settings.chunk_overlap,
        entity_extract_max_gleaning=2,
        llm_model_max_async=settings.llm_model_max_async,
        max_parallel_insert=2,
        # query 角色（最终答复生成）覆盖为本地 Qwen
        role_llm_configs={
            "query": RoleLLMConfig(
                func=_make_qwen_func(),
                max_async=settings.query_llm_model_max_async,
            ),
        },
        addon_params={"language": settings.language},
    )


async def ingest_book(
    file_path: str,
    max_chunks: int | None = None,
) -> dict:
    """加载并导入一本书到其独立 workspace（= 文件 basename），返回统计信息。

    PDF 走 LightRAG 的 FileProcessingPipeline（``apipeline_enqueue_documents``），
    经 ``LIGHTRAG_PARSER`` 路由到 Docling 服务做布局/OCR/表格/公式 VLM 级分析；
    其它格式（epub/docx/txt/md）保持既有本地抽取 + 字符切块 + ``ainsert`` 路径不变。

    注：``ainsert`` 只接受文本字符串（其 ``file_paths`` 仅用于 citation），无法触发
    文件解析管线；PDF 必须经 pipeline 入口（``docs_format="pending_parse"``），
    由 parse worker 按 ``file_paths`` 读文件并按 ``parse_engine`` 路由解析。
    """
    from pathlib import Path

    fname = Path(file_path).name
    is_pdf = Path(file_path).suffix.lower() == ".pdf"
    pdf_engine = (settings.pdf_parser_engine or "legacy").lower()
    use_pipeline_ocr = is_pdf and pdf_engine in ("docling", "mineru")

    logger.info(
        "ingest 开始: %s（workspace=%s, 路径=%s）",
        fname, fname, f"{pdf_engine} pipeline" if use_pipeline_ocr else "local loader",
    )
    # 每本书用 basename 作 workspace → 独立图 label、独立向量命名空间、独立 KV 子目录
    # ingest 是重写操作，独占实例（不入池），用完 finalize 避免连接泄漏。
    rag = _build_rag(workspace=fname)
    await rag.initialize_storages()
    total_chars = 0
    chunks_count = 0
    try:
        if use_pipeline_ocr:
            import shutil

            from lightrag.utils_pipeline import input_dir_path

            src_path = Path(file_path)
            if not src_path.is_absolute():
                src_path = Path.cwd() / src_path
            dest_dir = Path(input_dir_path()) / fname
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / src_path.name
            if not dest.exists() or dest.stat().st_size != src_path.stat().st_size:
                shutil.copy2(src_path, dest)
            logger.info("PDF 已拷入 LightRAG input 目录：%s (engine=%s)", dest, pdf_engine)
            await rag.apipeline_enqueue_documents(
                input="",
                file_paths=[src_path.name],
                docs_format="pending_parse",
                parse_engine=pdf_engine,
                process_options=settings.docling_process_options,
            )
            await rag.apipeline_process_enqueue_documents()
            # OCR 管线完成后立即从 LightRAG KV 构建本地 FTS5 BM25 索引
            try:
                from src.bm25_index import ensure_index_from_kv

                await asyncio.to_thread(ensure_index_from_kv, fname)
            except Exception as e:
                logger.warning("OCR 管线后构建 BM25 索引失败（不影响主图谱）: %r", e)
        else:
            # 非 OCR 路径：放入线程池做结构化抽取与边界感知分块，避免阻塞事件循环
            sections = await asyncio.to_thread(load_book_sections, file_path)
            section_chunks = await asyncio.to_thread(split_sections_into_chunks, sections)
            if max_chunks:
                section_chunks = section_chunks[:max_chunks]
            full_text = "\n\n".join(c["content"] for c in section_chunks)
            total_chars = sum(len(s.get("text", "")) for s in sections)
            chunks_count = len(section_chunks)
            await rag.ainsert(full_text, file_paths=[fname])
            # SAG 启发：同步构建零 LLM 成本的毫秒级本地 FTS5 BM25 索引（含章节/页码元数据）
            try:
                from src.bm25_index import index_book_chunks

                await asyncio.to_thread(index_book_chunks, fname, section_chunks)
            except Exception as e:
                logger.warning("BM25 索引构建失败（不影响主图谱）: %r", e)
    finally:
        try:
            await rag.finalize_storages()
        except Exception:
            pass
    # ingest 后使池中该 workspace 的旧实例失效（内容已变）
    try:
        from src.rag_pool import get_pool

        pool = await get_pool()
        await pool.invalidate(fname)
    except Exception:
        pass

    return {
        "file": str(file_path),
        "total_chars": total_chars,        # PDF 路由到 Docling/MinerU 时此值为 0（文本由服务端解析）
        "chunks": chunks_count,           # PDF OCR 路径同上；本地路径为切块数
        "workspace": fname,
        "working_dir": str(settings.working_dir),
        "parser": pdf_engine if is_pdf else "legacy",
    }
