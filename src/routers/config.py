"""健康检查、可视化配置中心、模型预设、密钥保存与实时连通性测试路由。"""
from __future__ import annotations

import time
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException
from openai import AsyncOpenAI
from pydantic import BaseModel

from config import (
    get_config_snapshot,
    save_config_updates,
    save_secret_updates,
    settings,
)
from src.runtime import safe_detail

router = APIRouter()


class TestConnectionRequest(BaseModel):
    target: Literal["extract_llm", "query_llm", "embedding", "rerank", "graph", "vector", "ocr"]
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None
    uri: str | None = None
    username: str | None = None
    password: str | None = None
    engine: str | None = None


MODEL_PRESETS = {
    "extract_llm": [
        {
            "id": "deepseek-flash",
            "name": "DeepSeek-V4.1-Flash（推荐 · 极速高性价比）",
            "badge": "推荐",
            "desc": "高并发实体关系抽取速度与成本最优解。",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-flash",
            "max_async": 4,
            "requires_key": True,
        },
        {
            "id": "deepseek-chat",
            "name": "DeepSeek-Chat（通用主力）",
            "badge": "通用",
            "desc": "综合推理与中文抽取质量均衡。",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat",
            "max_async": 4,
            "requires_key": True,
        },
        {
            "id": "glm-4.7",
            "name": "智谱 GLM-4.7（中文典籍强）",
            "badge": "中文强",
            "desc": "OpenAI 兼容接口，中文复杂人物关系抽取稳定。",
            "base_url": "https://open.bigmodel.cn/api/paas/v4",
            "model": "glm-4.7",
            "max_async": 2,
            "requires_key": True,
        },
        {
            "id": "qwen-plus",
            "name": "通义千问 Qwen-Plus（阿里云）",
            "badge": "长文本稳",
            "desc": "长文本吞吐稳定，适合大部头中文书籍。",
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "model": "qwen-plus",
            "max_async": 4,
            "requires_key": True,
        },
        {
            "id": "openai-4o-mini",
            "name": "OpenAI GPT-4o-mini（英文书优选）",
            "badge": "英文优选",
            "desc": "结构化抽取遵从度高，英文书籍表现出色。",
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-4o-mini",
            "max_async": 4,
            "requires_key": True,
        },
        {
            "id": "local-ollama",
            "name": "本地 Ollama · Qwen2.5-7B（离线免 Key）",
            "badge": "离线",
            "desc": "零 API 费用；建议 12GB+ 显存再用于长书抽取。",
            "base_url": "http://localhost:21434/v1",
            "model": "qwen2.5:7b-instruct",
            "max_async": 1,
            "requires_key": False,
        },
    ],
    "query_llm": [
        {
            "id": "deepseek-flash-query",
            "name": "DeepSeek-V4.1-Flash（云端 · 免本地 GPU）",
            "badge": "推荐",
            "desc": "无需本地显卡与 Ollama 容器，直接享受高并发极速流式问答。",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-flash",
            "max_async": 4,
            "requires_key": True,
        },
        {
            "id": "qwen-plus-query",
            "name": "通义千问 Qwen-Plus（云端）",
            "badge": "中文流畅",
            "desc": "中文总结与引用归因表达自然。",
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "model": "qwen-plus",
            "max_async": 4,
            "requires_key": True,
        },
        {
            "id": "ollama-qwen",
            "name": "本地 Ollama · Qwen2.5-7B（离线免 Key）",
            "badge": "离线",
            "desc": "本地短答复流式生成，笔记本 8GB 显卡可流畅运行。",
            "base_url": "http://localhost:21434/v1",
            "model": "qwen2.5:7b-instruct",
            "max_async": 1,
            "requires_key": False,
        },
        {
            "id": "llama-server",
            "name": "本地 llama.cpp（低显存优化 · 免 Key）",
            "badge": "低显存",
            "desc": "比 Ollama 更省显存与更快首字延迟。",
            "base_url": "http://localhost:8080/v1",
            "model": "qwen2.5-7b-instruct",
            "max_async": 2,
            "requires_key": False,
        },
        {
            "id": "vllm-sglang",
            "name": "vLLM / SGLang 推理集群（高并发）",
            "badge": "高并发",
            "desc": "支持 Prefix Caching 与连续批处理，多人并发吞吐最佳。",
            "base_url": "http://localhost:8000/v1",
            "model": "Qwen/Qwen2.5-7B-Instruct",
            "max_async": 8,
            "requires_key": False,
        },
    ],
    "embedding": [
        {
            "id": "sf-bge-m3",
            "name": "SiliconFlow · BAAI/bge-m3（推荐 · 双语均衡）",
            "badge": "推荐",
            "desc": "1024 维中英多语种向量，性价比极高。",
            "base_url": "https://api.siliconflow.cn/v1",
            "model": "BAAI/bge-m3",
            "dim": 1024,
            "requires_key": True,
        },
        {
            "id": "sf-qwen3-emb",
            "name": "SiliconFlow · Qwen3-Embedding-8B（高精度）",
            "badge": "高精度",
            "desc": "语义召回精度更高，适合复杂概念与跨语言检索。",
            "base_url": "https://api.siliconflow.cn/v1",
            "model": "Qwen/Qwen3-Embedding-8B",
            "dim": 4096,
            "requires_key": True,
        },
        {
            "id": "ollama-bge-m3",
            "name": "本地 Ollama · bge-m3（离线免 Key）",
            "badge": "离线",
            "desc": "无需外部 Embedding API Key，纯本地计算向量。",
            "base_url": "http://localhost:21434/v1",
            "model": "bge-m3",
            "dim": 1024,
            "requires_key": False,
        },
        {
            "id": "openai-emb",
            "name": "OpenAI · text-embedding-3-small（英文优选）",
            "badge": "英文",
            "desc": "1536 维标准 OpenAI 向量模型。",
            "base_url": "https://api.openai.com/v1",
            "model": "text-embedding-3-small",
            "dim": 1536,
            "requires_key": True,
        },
    ],
    "rerank": [
        {
            "id": "sf-bge-rerank",
            "name": "SiliconFlow · bge-reranker-v2-m3（推荐）",
            "badge": "推荐",
            "desc": "双语精排稳定，配合单次检索复用显著提升准确率。",
            "base_url": "https://api.siliconflow.cn/v1",
            "model": "BAAI/bge-reranker-v2-m3",
            "enable": True,
            "requires_key": True,
        },
        {
            "id": "sf-qwen3-rerank",
            "name": "SiliconFlow · Qwen3-Reranker-8B（多跳精排）",
            "badge": "进阶",
            "desc": "对长上下文与多跳证据排序表现更优。",
            "base_url": "https://api.siliconflow.cn/v1",
            "model": "Qwen/Qwen3-Reranker-8B",
            "enable": True,
            "requires_key": True,
        },
        {
            "id": "disable-rerank",
            "name": "关闭外部重排（零费用 · 极速）",
            "badge": "省钱",
            "desc": "跳过远程重排，仅依赖图谱 + 向量 + 本地 BM25。",
            "base_url": "",
            "model": "",
            "enable": False,
            "requires_key": False,
        },
    ],
    "ocr": [
        {
            "id": "legacy",
            "name": "本地 pypdf 轻量解析",
            "badge": "默认 · 零显存秒开",
            "desc": "适合文字版 PDF / EPUB / DOCX / TXT / MD，不占 GPU 显存、无需额外容器。",
            "engine": "legacy",
            "endpoint": "",
            "options": "R",
        },
        {
            "id": "docling",
            "name": "Docling 智能解析（VLM + OCR）",
            "badge": "扫描件 / 表格 / 公式",
            "desc": "支持复杂版面、扫描 OCR、表格与公式识别（需 --profile docling 启动容器）。",
            "engine": "docling",
            "endpoint": "http://localhost:5001",
            "options": "iteP",
        },
        {
            "id": "mineru",
            "name": "MinerU 学术排版解析",
            "badge": "中文论文 / 双栏强化",
            "desc": "中文复杂排版、双栏学术 PDF 与公式还原效果出众，支持自建 MinerU API。",
            "engine": "mineru",
            "endpoint": "http://localhost:8008",
            "options": "iteP",
        },
    ],
    "storage": {
        "graph": [
            {
                "id": "MemgraphStorage",
                "name": "Memgraph（收敛推荐）",
                "badge": "C++ 内存引擎 · 省 70% 内存",
                "desc": "原生兼容 Cypher 与 Bolt 协议，秒级启动，单机百本书图谱性能远超 JVM 引擎。",
            },
            {
                "id": "Neo4JStorage",
                "name": "Neo4j（经典大图）",
                "badge": "磁盘溢出 · 生态最全",
                "desc": "适合超大语料库超出物理内存的场景（需 --profile neo4j 启动）。",
            },
        ],
        "vector": [
            {
                "id": "NanoVectorDBStorage",
                "name": "本地 NanoVectorDB（收敛推荐）",
                "badge": "零独立容器 · 开箱即用",
                "desc": "向量直接随书落盘 rag_storage/<book>/，彻底省掉独立向量库容器与端口配置。",
            },
            {
                "id": "QdrantVectorDBStorage",
                "name": "Qdrant 独立向量服务",
                "badge": "高并发 / 百万级分块",
                "desc": "Rust 独立向量服务，支持高级过滤与大规模并发（需 --profile qdrant 启动）。",
            },
        ],
    },
}


@router.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@router.get("/config")
async def config_endpoint() -> dict:
    """返回分组配置快照（敏感字段 *** 只读，附带 secret_status）。"""
    return get_config_snapshot()


@router.get("/config/presets")
async def config_presets_endpoint() -> dict:
    """返回可视化配置中心使用的模型、OCR 与存储预设列表。"""
    return MODEL_PRESETS


@router.put("/config")
async def update_config_endpoint(updates: dict) -> dict:
    """更新非敏感配置字段并写回 config.yaml。"""
    if not isinstance(updates, dict) or not updates:
        raise HTTPException(status_code=422, detail="请求体需为非空 JSON 对象")
    try:
        return save_config_updates(updates)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("配置保存失败", e))


@router.put("/config/secrets")
async def update_secrets_endpoint(secrets: dict) -> dict:
    """将 API Key / 密码安全写回本地 .env 文件（绝不写入 config.yaml）。"""
    if not isinstance(secrets, dict) or not secrets:
        raise HTTPException(status_code=422, detail="请求体需为非空 JSON 对象")
    try:
        return save_secret_updates(secrets)
    except Exception as e:
        raise HTTPException(status_code=500, detail=safe_detail("密钥保存失败", e))


@router.post("/config/test-connection")
async def test_connection_endpoint(req: TestConnectionRequest) -> dict:
    """实时测试 LLM / Embedding / Rerank / 图数据库 / 向量库 / OCR 端点连通性。"""
    t0 = time.perf_counter()
    try:
        if req.target in ("extract_llm", "query_llm"):
            is_extract = req.target == "extract_llm"
            key = req.api_key or (settings.llm_api_key if is_extract else settings.query_llm_api_key)
            base_url = req.base_url or (settings.llm_base_url if is_extract else settings.query_llm_base_url)
            model = req.model or (settings.llm_model if is_extract else settings.query_llm_model)
            client = AsyncOpenAI(api_key=key or "ollama", base_url=base_url, timeout=15.0)
            resp = await client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "Reply OK only."}],
                max_tokens=12,
            )
            reply = (resp.choices[0].message.content or "").strip()
            return {
                "ok": True,
                "latency_ms": round((time.perf_counter() - t0) * 1000),
                "detail": f"连接成功，模型 {resp.model or model} 返回：{reply[:40]}",
            }

        if req.target == "embedding":
            key = req.api_key or settings.embedding_api_key
            base_url = req.base_url or settings.embedding_base_url
            model = req.model or settings.embedding_model
            client = AsyncOpenAI(api_key=key or "ollama", base_url=base_url, timeout=15.0)
            resp = await client.embeddings.create(model=model, input=["hello"])
            dim = len(resp.data[0].embedding) if resp.data else 0
            return {
                "ok": True,
                "latency_ms": round((time.perf_counter() - t0) * 1000),
                "detail": f"Embedding 正常，返回维度：{dim}",
            }

        if req.target == "rerank":
            key = req.api_key or settings.rerank_api_key
            base_url = (req.base_url or settings.rerank_base_url or "").rstrip("/")
            model = req.model or settings.rerank_model
            if not base_url:
                return {"ok": False, "latency_ms": 0, "detail": "未填写 Rerank Base URL"}
            async with httpx.AsyncClient(timeout=15.0) as hc:
                r = await hc.post(
                    f"{base_url}/rerank",
                    headers={"Authorization": f"Bearer {key}"},
                    json={"model": model, "query": "test", "documents": ["hello world"]},
                )
                r.raise_for_status()
            return {
                "ok": True,
                "latency_ms": round((time.perf_counter() - t0) * 1000),
                "detail": f"Rerank 服务正常（HTTP {r.status_code}）",
            }

        if req.target == "graph":
            from neo4j import AsyncGraphDatabase

            uri = req.uri or settings.neo4j_uri
            user = req.username if req.username is not None else settings.neo4j_username
            pwd = req.password or settings.neo4j_password
            driver = AsyncGraphDatabase.driver(uri, auth=(user, pwd) if user else None)
            try:
                async with driver.session() as sess:
                    res = await sess.run("RETURN 1 AS ok")
                    await res.single()
            finally:
                await driver.close()
            return {
                "ok": True,
                "latency_ms": round((time.perf_counter() - t0) * 1000),
                "detail": f"Bolt 图数据库连通成功：{uri}",
            }

        if req.target == "vector":
            if (req.engine or settings.vector_storage) == "NanoVectorDBStorage":
                return {
                    "ok": True,
                    "latency_ms": 1,
                    "detail": "本地 NanoVectorDB 零容器模式无需外部服务，直接可用",
                }
            url = (req.base_url or settings.qdrant_url).rstrip("/")
            async with httpx.AsyncClient(timeout=10.0) as hc:
                r = await hc.get(f"{url}/collections")
                r.raise_for_status()
            return {
                "ok": True,
                "latency_ms": round((time.perf_counter() - t0) * 1000),
                "detail": f"Qdrant 连通成功：{url}",
            }

        if req.target == "ocr":
            eng = (req.engine or settings.pdf_parser_engine or "legacy").lower()
            if eng == "legacy":
                return {
                    "ok": True,
                    "latency_ms": 1,
                    "detail": "本地 pypdf 解析就绪（零显存、无需外部容器）",
                }
            endpoint = (req.base_url or (settings.mineru_endpoint if eng == "mineru" else settings.docling_endpoint) or "").rstrip("/")
            if not endpoint:
                return {"ok": False, "latency_ms": 0, "detail": f"未配置 {eng} 服务地址"}
            async with httpx.AsyncClient(timeout=10.0) as hc:
                r = await hc.get(f"{endpoint}/health")
                if r.status_code >= 400:
                    r = await hc.get(endpoint)
                r.raise_for_status()
            return {
                "ok": True,
                "latency_ms": round((time.perf_counter() - t0) * 1000),
                "detail": f"{eng} 解析服务在线：{endpoint}",
            }

        return {"ok": False, "latency_ms": 0, "detail": "未知测试目标"}
    except Exception as e:
        return {
            "ok": False,
            "latency_ms": round((time.perf_counter() - t0) * 1000),
            "detail": f"{type(e).__name__}: {str(e)[:200]}",
        }
