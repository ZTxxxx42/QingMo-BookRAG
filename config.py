"""全局配置：YAML 业务主源 + .env 密钥隔离 + 运行时热生效。

优先级分层：
- **敏感密钥**（`*_api_key` / `neo4j_password` / `admin_api_token`）：仅从环境变量 / `.env` 读取，
  绝不落盘到 `config.yaml`，绝不明文回传前端。
- **非敏感业务配置**：`config.yaml > 环境变量 > 代码默认值`，保证用户在 `/settings` 界面
  保存的模型、OCR、检索与存储配置**立即热生效且重启后不会被 `.env` 旧值覆盖**。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

load_dotenv()

# 本地容器服务（Memgraph / Qdrant / Ollama / Docling）必须绕过系统代理，避免 502。
_no_proxy = os.environ.get("NO_PROXY", "")
for _h in ("localhost", "127.0.0.1"):
    if _h not in _no_proxy:
        _no_proxy = f"{_no_proxy},{_h}" if _no_proxy else _h
os.environ["NO_PROXY"] = _no_proxy
os.environ["no_proxy"] = _no_proxy

PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = PROJECT_ROOT / "data" / "books"


def _resolve_config_yaml() -> Path:
    raw = (os.getenv("CONFIG_YAML_PATH") or "").strip()
    if not raw:
        return PROJECT_ROOT / "config.yaml"
    p = Path(raw)
    return p if p.is_absolute() else PROJECT_ROOT / p


_CONFIG_YAML = _resolve_config_yaml()


def _load_yaml() -> dict:
    """读 config.yaml（若存在）→ dict；不存在或解析失败返回空 dict。"""
    if not _CONFIG_YAML.exists() or not _CONFIG_YAML.is_file():
        return {}
    try:
        with _CONFIG_YAML.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_YAML = _load_yaml()


def _cfg(env_key: str, yaml_key: str, default: Any, cast=str):
    """按 ``config.yaml > 环境变量 > 代码默认值`` 解析单个非敏感配置值。"""
    raw = _YAML.get(yaml_key)
    if raw is None or raw == "":
        raw = os.getenv(env_key)
    if raw is None or raw == "":
        raw = default
    if raw is None:
        return None
    if cast is bool:
        return raw if isinstance(raw, bool) else str(raw).strip().lower() == "true"
    return cast(raw)


def _resolve_path_cfg(raw: str | Path) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else PROJECT_ROOT / p


@dataclass
class Settings:
    # --- LLM：实体抽取 / 关键词抽取（OpenAI 兼容）---
    llm_binding: str = field(default_factory=lambda: _cfg("LLM_BINDING", "llm_binding", "openai"))
    llm_api_key: str = field(default_factory=lambda: os.getenv("LLM_API_KEY", ""))
    llm_base_url: str | None = field(default_factory=lambda: _cfg("LLM_BASE_URL", "llm_base_url", "https://api.deepseek.com/v1"))
    llm_model: str = field(default_factory=lambda: _cfg("LLM_MODEL", "llm_model", "deepseek-chat"))
    llm_streaming: bool = field(default_factory=lambda: _cfg("LLM_STREAMING", "llm_streaming", True, bool))
    llm_model_max_async: int = field(default_factory=lambda: _cfg("LLM_MODEL_MAX_ASYNC", "llm_model_max_async", 4, int))
    llm_rate_limit_retries: int = field(default_factory=lambda: _cfg("LLM_RATE_LIMIT_RETRIES", "llm_rate_limit_retries", 4, int))
    llm_connection_retries: int = field(default_factory=lambda: _cfg("LLM_CONNECTION_RETRIES", "llm_connection_retries", 3, int))

    # --- Query LLM：最终答复生成（OpenAI 兼容，支持云端或本地 Ollama）---
    query_llm_api_key: str = field(default_factory=lambda: os.getenv("QUERY_LLM_API_KEY", ""))
    query_llm_base_url: str | None = field(default_factory=lambda: _cfg("QUERY_LLM_BASE_URL", "query_llm_base_url", "https://api.deepseek.com/v1"))
    query_llm_model: str = field(default_factory=lambda: _cfg("QUERY_LLM_MODEL", "query_llm_model", "deepseek-chat"))
    query_llm_streaming: bool = field(default_factory=lambda: _cfg("QUERY_LLM_STREAMING", "query_llm_streaming", True, bool))
    query_llm_model_max_async: int = field(default_factory=lambda: _cfg("QUERY_LLM_MODEL_MAX_ASYNC", "query_llm_model_max_async", 4, int))

    # --- Embedding（OpenAI 兼容 /v1/embeddings）---
    embedding_binding: str = field(default_factory=lambda: _cfg("EMBEDDING_BINDING", "embedding_binding", "openai"))
    embedding_api_key: str = field(default_factory=lambda: os.getenv("EMBEDDING_API_KEY", ""))
    embedding_base_url: str | None = field(default_factory=lambda: _cfg("EMBEDDING_BASE_URL", "embedding_base_url", "https://api.siliconflow.cn/v1"))
    embedding_model: str = field(default_factory=lambda: _cfg("EMBEDDING_MODEL", "embedding_model", "BAAI/bge-m3"))
    embedding_dim: int = field(default_factory=lambda: _cfg("EMBEDDING_DIM", "embedding_dim", 1024, int))

    # --- Rerank（SiliconFlow / Jina / Cohere 风格 /v1/rerank）---
    rerank_model: str = field(default_factory=lambda: _cfg("RERANK_MODEL", "rerank_model", "BAAI/bge-reranker-v2-m3"))
    rerank_api_key: str = field(default_factory=lambda: os.getenv("RERANK_API_KEY", ""))
    rerank_base_url: str | None = field(default_factory=lambda: _cfg("RERANK_BASE_URL", "rerank_base_url", "https://api.siliconflow.cn/v1"))
    enable_rerank: bool = field(default_factory=lambda: _cfg("ENABLE_RERANK", "enable_rerank", True, bool))

    # --- 存储层收敛配置（图数据库 + 向量存储）---
    graph_storage: str = field(default_factory=lambda: _cfg("GRAPH_STORAGE", "graph_storage", "NetworkXStorage"))
    vector_storage: str = field(default_factory=lambda: _cfg("VECTOR_STORAGE", "vector_storage", "NanoVectorDBStorage"))

    # --- 向量库：Qdrant（可选，vector_storage=QdrantVectorDBStorage 时生效）---
    qdrant_url: str = field(default_factory=lambda: _cfg("QDRANT_URL", "qdrant_url", "http://localhost:16333"))
    qdrant_api_key: str | None = field(default_factory=lambda: os.getenv("QDRANT_API_KEY") or None)

    # --- 图数据库（Bolt 协议：Memgraph / Neo4j 通用）---
    neo4j_uri: str = field(default_factory=lambda: _cfg("NEO4J_URI", "neo4j_uri", "bolt://localhost:7687"))
    neo4j_username: str = field(default_factory=lambda: _cfg("NEO4J_USERNAME", "neo4j_username", "neo4j"))
    neo4j_password: str = field(default_factory=lambda: os.getenv("NEO4J_PASSWORD", "bookgraph123"))

    # --- 多人服务安全与鉴权 ---
    # 留空则本地免鉴权；生产/多人部署在 .env 中设置后，所有管理与写接口强制校验 X-Admin-Token / Bearer。
    admin_api_token: str = field(default_factory=lambda: os.getenv("ADMIN_API_TOKEN", ""))
    # 是否允许连通性测试访问内网/环回地址（用于测试本机 Ollama / Docker 容器，仍始终阻断云元数据 IP）。
    allow_private_test_urls: bool = field(default_factory=lambda: _cfg("ALLOW_PRIVATE_TEST_URLS", "allow_private_test_urls", True, bool))

    # --- 存储 / 分块 ---
    working_dir: Path = field(
        default_factory=lambda: _resolve_path_cfg(_cfg("WORKING_DIR", "working_dir", "rag_storage"))
    )
    chunk_size: int = field(default_factory=lambda: _cfg("CHUNK_SIZE", "chunk_size", 1200, int))
    chunk_overlap: int = field(default_factory=lambda: _cfg("CHUNK_OVERLAP", "chunk_overlap", 100, int))
    language: str = field(default_factory=lambda: _cfg("LANGUAGE", "language", "chinese"))

    # --- PDF / OCR 智能解析路由 ---
    pdf_parser_engine: str = field(default_factory=lambda: _cfg("PDF_PARSER_ENGINE", "pdf_parser_engine", "legacy"))
    lightrag_parser: str = field(default_factory=lambda: _cfg(
        "LIGHTRAG_PARSER", "lightrag_parser", "pdf:docling-iteP,*:legacy-R"))
    docling_endpoint: str | None = field(default_factory=lambda: _cfg(
        "DOCLING_ENDPOINT", "docling_endpoint", "http://localhost:5001"))
    mineru_endpoint: str | None = field(default_factory=lambda: _cfg(
        "MINERU_ENDPOINT", "mineru_endpoint", None))
    docling_process_options: str = field(default_factory=lambda: _cfg(
        "DOCLING_PROCESS_OPTIONS", "docling_process_options", "iteP"))

    # --- 查询 / 检索质量 ---
    top_k: int = field(default_factory=lambda: _cfg("TOP_K", "top_k", 40, int))
    chunk_top_k: int = field(default_factory=lambda: _cfg("CHUNK_TOP_K", "chunk_top_k", 12, int))
    min_rerank_score: float = field(default_factory=lambda: _cfg("MIN_RERANK_SCORE", "min_rerank_score", 0.3, float))
    include_references: bool = field(default_factory=lambda: _cfg("INCLUDE_REFERENCES", "include_references", True, bool))
    response_type: str = field(default_factory=lambda: _cfg("RESPONSE_TYPE", "response_type", "Single Paragraph"))
    # 送入答复模型的参考证据最大字符预算（防止小上下文模型溢出）。
    max_context_chars: int = field(default_factory=lambda: _cfg("MAX_CONTEXT_CHARS", "max_context_chars", 12000, int))

    # --- Query 容错护栏（硬拒答 + 改写 + BM25 补强）---
    min_hit_count: int = field(default_factory=lambda: _cfg("MIN_HIT_COUNT", "min_hit_count", 1, int))
    hard_refuse_threshold: float = field(default_factory=lambda: _cfg("HARD_REFUSE_THRESHOLD", "hard_refuse_threshold", 0.3, float))
    hard_refuse_answer: str = field(
        default_factory=lambda: _cfg("HARD_REFUSE_ANSWER", "hard_refuse_answer", "知识库中未找到足够信息回答此问题。")
    )
    enable_query_rewrite: bool = field(default_factory=lambda: _cfg("ENABLE_QUERY_REWRITE", "enable_query_rewrite", False, bool))
    enable_bm25_supplement: bool = field(default_factory=lambda: _cfg("ENABLE_BM25_SUPPLEMENT", "enable_bm25_supplement", True, bool))
    max_upload_size_mb: int = field(default_factory=lambda: _cfg("MAX_UPLOAD_SIZE_MB", "max_upload_size_mb", 100, int))

    # --- LLM 调用鲁棒性 + SSE/CORS ---
    llm_timeout: float = field(default_factory=lambda: _cfg("LLM_TIMEOUT", "llm_timeout", 60, float))
    query_llm_timeout: float = field(default_factory=lambda: _cfg("QUERY_LLM_TIMEOUT", "query_llm_timeout", 120, float))
    stream_first_token_timeout: float = field(default_factory=lambda: _cfg("STREAM_FIRST_TOKEN_TIMEOUT", "stream_first_token_timeout", 60, float))
    stream_heartbeat_interval: float = field(default_factory=lambda: _cfg("STREAM_HEARTBEAT_INTERVAL", "stream_heartbeat_interval", 15, float))
    cors_origins: str = field(default_factory=lambda: _cfg("CORS_ORIGINS", "cors_origins", ""))

    # --- 日志 ---
    log_level: str = field(default_factory=lambda: _cfg("LOG_LEVEL", "log_level", "INFO").upper())
    log_dir: Path = field(default_factory=lambda: _resolve_path_cfg(_cfg("LOG_DIR", "log_dir", "logs")))

    # --- 输入校验 ---
    max_question_length: int = field(default_factory=lambda: _cfg("MAX_QUESTION_LENGTH", "max_question_length", 2000, int))
    max_book_name_length: int = field(default_factory=lambda: _cfg("MAX_BOOK_NAME_LENGTH", "max_book_name_length", 200, int))
    max_history_turns: int = field(default_factory=lambda: _cfg("MAX_HISTORY_TURNS", "max_history_turns", 10, int))

    # --- 并发硬化 ---
    rag_pool_size: int = field(default_factory=lambda: _cfg("RAG_POOL_SIZE", "rag_pool_size", 5, int))
    global_extract_concurrency: int = field(default_factory=lambda: _cfg("GLOBAL_EXTRACT_CONCURRENCY", "global_extract_concurrency", 2, int))
    global_keyword_concurrency: int = field(default_factory=lambda: _cfg("GLOBAL_KEYWORD_CONCURRENCY", "global_keyword_concurrency", 2, int))
    global_query_concurrency: int = field(default_factory=lambda: _cfg("GLOBAL_QUERY_CONCURRENCY", "global_query_concurrency", 2, int))
    global_embedding_concurrency: int = field(default_factory=lambda: _cfg("GLOBAL_EMBEDDING_CONCURRENCY", "global_embedding_concurrency", 4, int))
    global_rerank_concurrency: int = field(default_factory=lambda: _cfg("GLOBAL_RERANK_CONCURRENCY", "global_rerank_concurrency", 4, int))
    max_concurrent_requests: int = field(default_factory=lambda: _cfg("MAX_CONCURRENT_REQUESTS", "max_concurrent_requests", 8, int))
    max_concurrent_ingest: int = field(default_factory=lambda: _cfg("MAX_CONCURRENT_INGEST", "max_concurrent_ingest", 1, int))
    query_overall_timeout: float = field(default_factory=lambda: _cfg("QUERY_OVERALL_TIMEOUT", "query_overall_timeout", 180, float))
    task_ttl: float = field(default_factory=lambda: _cfg("TASK_TTL", "task_ttl", 3600, float))

    # --- 会话存储 ---
    session_dir: Path = field(
        default_factory=lambda: _resolve_path_cfg(_cfg("SESSION_DIR", "session_dir", "sessions"))
    )
    session_title_length: int = field(default_factory=lambda: _cfg("SESSION_TITLE_LENGTH", "session_title_length", 30, int))

    def ensure_dirs(self) -> None:
        self.working_dir.mkdir(parents=True, exist_ok=True)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.session_dir.mkdir(parents=True, exist_ok=True)


settings = Settings()


# ---------- 配置 UI 与热更新辅助 ----------

_SECRET_FIELDS = {
    "llm_api_key",
    "query_llm_api_key",
    "embedding_api_key",
    "rerank_api_key",
    "qdrant_api_key",
    "neo4j_password",
    "admin_api_token",
}

_PATH_FIELDS = {"working_dir", "log_dir", "session_dir"}

# 只有这些进程启动期挂载项改动时才需要重启；其余模型/检索/存储/OCR 均支持运行时热生效。
_RESTART_ONLY_FIELDS = {
    "cors_origins",
    "log_dir",
    "working_dir",
    "session_dir",
    "rag_pool_size",
    "max_concurrent_requests",
    "max_concurrent_ingest",
    "global_extract_concurrency",
    "global_keyword_concurrency",
    "global_query_concurrency",
    "global_embedding_concurrency",
    "global_rerank_concurrency",
}

CONFIG_GROUPS: list[tuple[str, list[str]]] = [
    ("LLM 抽取（Entity Extraction）", ["llm_binding", "llm_api_key", "llm_base_url", "llm_model", "llm_streaming", "llm_model_max_async"]),
    ("Query LLM 答复（Answer Generation）", ["query_llm_api_key", "query_llm_base_url", "query_llm_model", "query_llm_streaming", "query_llm_model_max_async"]),
    ("Embedding（向量嵌入）", ["embedding_binding", "embedding_api_key", "embedding_base_url", "embedding_model", "embedding_dim"]),
    ("Rerank（重排模型）", ["rerank_model", "rerank_api_key", "rerank_base_url", "enable_rerank"]),
    ("存储层架构（图谱 + 向量）", ["graph_storage", "vector_storage", "neo4j_uri", "neo4j_username", "neo4j_password", "qdrant_url", "qdrant_api_key"]),
    ("安全与鉴权", ["admin_api_token", "allow_private_test_urls"]),
    ("存储 / 分块", ["working_dir", "chunk_size", "chunk_overlap", "language"]),
    ("PDF / OCR 智能解析", ["pdf_parser_engine", "docling_endpoint", "mineru_endpoint", "lightrag_parser", "docling_process_options"]),
    ("查询 / 检索质量", ["top_k", "chunk_top_k", "min_rerank_score", "include_references", "response_type", "max_context_chars"]),
    ("Query 容错护栏（A1）", ["min_hit_count", "hard_refuse_threshold", "hard_refuse_answer", "enable_query_rewrite", "enable_bm25_supplement"]),
    ("LLM 鲁棒性 + SSE/CORS（A2/A4）", ["llm_timeout", "query_llm_timeout", "stream_first_token_timeout", "stream_heartbeat_interval", "cors_origins"]),
    ("日志", ["log_level", "log_dir"]),
    ("输入校验（A0）", ["max_question_length", "max_book_name_length", "max_history_turns", "max_upload_size_mb"]),
    ("并发硬化（B0/B1/B2）", ["rag_pool_size", "global_extract_concurrency", "global_keyword_concurrency", "global_query_concurrency", "global_embedding_concurrency", "global_rerank_concurrency", "max_concurrent_requests", "max_concurrent_ingest", "query_overall_timeout", "task_ttl"]),
    ("会话存储", ["session_dir", "session_title_length"]),
]

_SECRET_ENV_MAP = {
    "llm_api_key": "LLM_API_KEY",
    "query_llm_api_key": "QUERY_LLM_API_KEY",
    "embedding_api_key": "EMBEDDING_API_KEY",
    "rerank_api_key": "RERANK_API_KEY",
    "qdrant_api_key": "QDRANT_API_KEY",
    "neo4j_password": "NEO4J_PASSWORD",
    "admin_api_token": "ADMIN_API_TOKEN",
}


def _cast_for(name: str):
    v = getattr(settings, name)
    if isinstance(v, bool):
        return bool
    if isinstance(v, int):
        return int
    if isinstance(v, float):
        return float
    return str


def sync_process_env_from_settings() -> None:
    """将 LightRAG 内部从 os.environ 读取的连接/解析参数与当前 settings 同步。"""
    os.environ["NEO4J_URI"] = settings.neo4j_uri
    os.environ["NEO4J_USERNAME"] = settings.neo4j_username
    os.environ["NEO4J_PASSWORD"] = settings.neo4j_password
    os.environ["MEMGRAPH_URI"] = settings.neo4j_uri
    os.environ["MEMGRAPH_USERNAME"] = settings.neo4j_username
    os.environ["MEMGRAPH_PASSWORD"] = settings.neo4j_password
    os.environ["MIN_RERANK_SCORE"] = str(settings.min_rerank_score)
    os.environ["LIGHTRAG_PARSER"] = settings.lightrag_parser
    if settings.vector_storage == "QdrantVectorDBStorage":
        os.environ["QDRANT_URL"] = settings.qdrant_url
        if settings.qdrant_api_key:
            os.environ["QDRANT_API_KEY"] = settings.qdrant_api_key
    if settings.docling_endpoint:
        os.environ["DOCLING_ENDPOINT"] = settings.docling_endpoint
    else:
        os.environ.pop("DOCLING_ENDPOINT", None)
    if settings.mineru_endpoint:
        os.environ["MINERU_ENDPOINT"] = settings.mineru_endpoint
    else:
        os.environ.pop("MINERU_ENDPOINT", None)


def get_config_snapshot() -> dict:
    """返回分组配置快照：{groups, values, secret_status, auth_enabled, needs_restart}。"""
    groups = []
    values: dict = {}
    secret_status: dict[str, bool] = {}
    for label, names in CONFIG_GROUPS:
        fields = []
        for name in names:
            is_secret = name in _SECRET_FIELDS
            raw_v = getattr(settings, name)
            if is_secret:
                value = "***"
                configured = bool(raw_v) and not str(raw_v).startswith("sk-YOUR_")
                secret_status[name] = configured
            else:
                value = str(raw_v) if isinstance(raw_v, Path) else ("" if raw_v is None else raw_v)
                values[name] = value
            fields.append({
                "name": name,
                "value": value,
                "is_secret": is_secret,
                "configured": secret_status.get(name, True),
                "type": _cast_for(name).__name__,
            })
        groups.append({"label": label, "fields": fields})
    return {
        "groups": groups,
        "values": values,
        "secret_status": secret_status,
        "auth_enabled": bool(settings.admin_api_token),
        "needs_restart": False,
    }


def save_secret_updates(secrets: dict) -> dict:
    """将敏感字段安全写回本地 .env 文件（绝不写入 config.yaml），并热更新内存 settings。"""
    env_file = PROJECT_ROOT / ".env"
    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []

    saved, skipped = [], []
    for name, raw_val in secrets.items():
        if name not in _SECRET_ENV_MAP:
            skipped.append(name)
            continue
        # 禁止换行符注入其它环境变量行
        val = str(raw_val or "").replace("\r", "").replace("\n", "").strip()
        if not val or val == "***":
            skipped.append(name)
            continue
        env_key = _SECRET_ENV_MAP[name]
        updated = False
        for i, line in enumerate(lines):
            if line.strip().startswith(f"{env_key}="):
                lines[i] = f"{env_key}={val}"
                updated = True
                break
        if not updated:
            lines.append(f"{env_key}={val}")
        os.environ[env_key] = val
        setattr(settings, name, val)
        saved.append(name)

    if saved:
        env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        sync_process_env_from_settings()
    return {"saved": saved, "skipped": skipped, "needs_restart": False, "hot_reloaded": bool(saved)}


def save_config_updates(updates: dict) -> dict:
    """把非敏感字段更新写回 config.yaml 并同步热更新内存 settings 单例。"""
    valid_names = {n for _, names in CONFIG_GROUPS for n in names}
    saved, skipped = [], []
    existing: dict = _load_yaml()
    needs_restart = False

    for name, raw in updates.items():
        if name not in valid_names or name in _SECRET_FIELDS:
            skipped.append(name)
            continue
        cast = _cast_for(name)
        try:
            if cast is bool:
                val = raw if isinstance(raw, bool) else str(raw).strip().lower() == "true"
            elif cast is int:
                val = int(raw)
            elif cast is float:
                val = float(raw)
            else:
                val = str(raw).strip()
                if val == "" and name in {"llm_base_url", "query_llm_base_url", "embedding_base_url", "rerank_base_url", "docling_endpoint", "mineru_endpoint"}:
                    val = None
        except (ValueError, TypeError):
            skipped.append(name)
            continue

        if val is None:
            existing.pop(name, None)
        else:
            existing[name] = val

        # 同步热更新内存单例
        if name in _PATH_FIELDS:
            setattr(settings, name, _resolve_path_cfg(val))
        else:
            setattr(settings, name, val)

        if name in _RESTART_ONLY_FIELDS:
            needs_restart = True
        saved.append(name)

    _CONFIG_YAML.parent.mkdir(parents=True, exist_ok=True)
    with _CONFIG_YAML.open("w", encoding="utf-8") as f:
        yaml.safe_dump(existing, f, allow_unicode=True, sort_keys=False, default_flow_style=False)

    if saved:
        sync_process_env_from_settings()

    return {
        "saved": saved,
        "skipped": skipped,
        "needs_restart": needs_restart,
        "hot_reloaded": bool(saved) and not needs_restart,
    }
