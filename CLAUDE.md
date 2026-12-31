# CLAUDE.md

本文件为 AI 编程助手提供本仓库的架构约定、运行命令与关键约束（v1.1）。

## 项目定位

**青墨书斋（QingMo-BookRAG）**：将一整本书（PDF / EPUB / DOCX / TXT / MD）转化为独立的知识图谱与混合检索库（LightRAG + 图数据库 + 本地/独立向量库 + 章节感知 SQLite FTS5 BM25 补强），通过 FastAPI（SSE 流式）与一体化 Web 前端提供问答、图谱探索、热更新可视化配置、可观测性追踪与自动化评测。

- **一书一图谱隔离**：LightRAG `workspace` = 书的 basename，隔离图数据库标签、向量命名空间、KV 目录（`rag_storage/<book>/`）与本地 BM25 库（`rag_storage/<book>/bm25.db`）。设计上不做跨书合并。
- **默认轻量收敛栈**：默认 `MemgraphStorage` + `NanoVectorDBStorage` + `SQLite WAL`（仅 2 个容器：`memgraph` + `app`）；`Neo4JStorage`（宿主机映射 `17687:7687` 避免与 Memgraph `7687` 冲突）、`QdrantVectorDBStorage`、`Ollama`、`Docling` 作为可选 Compose `profiles` 与配置中心选项按需启用。
- **配置分层与密钥隔离**：
  - **非敏感业务配置**：优先级 `config.yaml > 环境变量 > 代码默认值`，确保 `/settings` 写入的 `config.yaml` 立即热生效且重启后不被 `.env` 旧值覆盖。
  - **敏感密钥**（`LLM_API_KEY`、`QUERY_LLM_API_KEY`、`EMBEDDING_API_KEY`、`RERANK_API_KEY`、`QDRANT_API_KEY`、`NEO4J_PASSWORD`、`ADMIN_API_TOKEN`）：仅从 `.env` / 环境变量读取，绝不落盘到 `config.yaml` 或明文回传前端。

## 常用命令

```bash
# 运行全部单元测试（无需外部图库或 LLM，依赖 .venv 中的 pytest）
pytest -v

# 运行离线零成本 RAG 评测（构建临时 BM25 索引，对比 1-hop vs 2-hop 与拒答护栏）
python eval/run_eval.py --mode offline
python eval/run_eval.py --mode offline --json-out eval/report_offline.json --strict

# 运行在线端到端评测（需先入库 eval/sample_book.md）
python eval/run_eval.py --mode online --book sample_book.md --query-mode hybrid

# 启动后端（默认 8000，若被占用可用 8010）
uvicorn src.api:app --host 127.0.0.1 --port 8000 --reload

# 启动基础容器（默认仅 memgraph + app）
docker compose up -d
# 按需启用扩展服务
docker compose --profile neo4j --profile qdrant --profile ollama --profile docling up -d

# CLI
python main.py ingest --file data/books/sample.pdf [--max-chunks N]
python main.py query --question "..." --mode hybrid --book sample.pdf
python main.py documents list
python main.py stats [--book sample.pdf]
```

## 模块架构

- `config.py`：单一 `Settings` dataclass，非敏感配置按 `config.yaml > env > default` 解析，密钥仅读 `.env`；提供 `sync_process_env_from_settings()`、`get_config_snapshot()`（脱敏 `***` + `secret_status` + `auth_enabled`）、`save_config_updates()`（写 `config.yaml` 并热更新内存单例）与 `save_secret_updates()`（白名单密钥写回 `.env`）。import 时自动设置 `NO_PROXY=localhost,127.0.0.1`。
- `src/security.py`：多人部署安全防线——`require_admin`（可选 `ADMIN_API_TOKEN`，校验 `X-Admin-Token` 或 `Bearer`，常数时间比对）、`validate_outbound_url`（SSRF 校验，永封云元数据 IP，受 `allow_private_test_urls` 控制私网放行）、`assert_read_only_cypher`（拦截 `;`、`CALL` 与写/管理语句，仅允许读查询开头）。
- `src/observability.py`：纯 ASGI `RequestIdMiddleware`（零缓冲透传/生成 `X-Request-ID`，兼容 SSE 流）、`RequestIdFilter`（日志注入 `[request_id]`）与 200 条容量内存环形追踪缓冲（`record_query_trace` / `get_recent_traces`）。
- `src/runtime.py`：并发闸与 `reload_runtime_state()`（配置/密钥更新后异步刷新目录、清空 `RagPool`、重置 LLM/远端 httpx 客户端与 Bolt 驱动，实现免重启热生效）。
- `src/api.py`：FastAPI 装配入口（挂载 `RequestIdMiddleware`、配置统一日志、`lifespan` 初始化 SQLite、恢复中断任务、启动 `RagPool`），挂载 `/static`、`/`、`/settings` 与 5 个业务路由模块。
- `src/routers/`：
  - `query.py`：`/query` 与 `/chat`（支持 `mix` 模式，SSE 流式输出 `queue / references / token / refuse / meta / error / done`）。
  - `sessions.py`：`/sessions` 多用户 CRUD（主键 `id`，按 `user_id` 隔离，越权返回 404）。
  - `documents.py`：`/documents/upload`、`/ingest`、`/ingest/async`、`/documents/*`、`/tasks/*`、实体/关系维护；所有写接口受 `require_admin` 保护，所有 Web 路径经 `resolve_book_path(..., strict_dir=True)` 限制在 `DATA_DIR` 内。
  - `graph.py`：`/stats`、`/graph`、`/graph/top`、`/cypher`（`require_admin` + `assert_read_only_cypher` + 驱动层强制只读事务三重防护）。
  - `config.py`：`/health`、`/config`、`/config/presets`（现役真实模型 slug）、`/config/secrets`、`/config/test-connection`（SSRF 校验 + Qdrant `api-key` 支持）、`GET /metrics/recent`（管理员鉴权）；配置/密钥保存后自动触发 `reload_runtime_state()`。
- `src/loader.py`：多格式书籍加载、`load_book_sections()`（提取章节与页码）、句界/段界优先分块 `split_into_chunks()` / `split_sections_into_chunks()`、以及支持 `strict_dir=True` 越界检查的 `resolve_book_path()`。
- `src/bm25_index.py`：SQLite FTS5 中英双语 BM25 索引（含 `chapter` / `page` 元数据、旧表兼容迁移）、基于 `term_coverage` 与 `bm25_strength` 校准的相关度评分、确定性保序二跳伪相关反馈（`iterative_bm25_search`）。
- `src/db.py`、`src/session_store.py`、`src/task_store.py`：SQLite WAL 持久化，按唯一 DB 路径缓存单次 Schema 初始化（避免每次 `get_conn()` 重复 DDL），校验 `session_id` 正则白名单，启动时恢复中断导入任务。
- `src/rag_pool.py` & `src/remote_models.py`：多书 `RagPool`（带构造异常回滚与 `invalidate_all()` 热失效）以及复用连接池且支持 `reset_remote_clients()` 的远端 Embedding/Rerank 客户端。
- `src/graph_builder.py`：按 `settings` 动态同步环境变量并装配 LightRAG；通过 `asyncio.to_thread` 非阻塞执行书籍分块与 BM25 建库；支持 Docling/MinerU 管线入库后自动回填 BM25。
- `src/query.py`：单次检索复用、支持 `mix` 模式、`reset_llm_caches()`、校准 BM25 防拒答绕过校验、去重与 `max_context_chars` 上下文预算、富引用（`chapter / page / snippet / source / hop`）、分阶段耗时 `meta` 与 `record_query_trace()` 埋点。
- `static/index.html`、`static/app.css`、`static/app.js`：一体化「青墨书斋」前端（`DOMPurify` XSS 清洗、富引用卡片、`refuse`/`meta` SSE 渲染、管理员令牌 `sessionStorage` + `X-Admin-Token` 自动携带、配置热生效提示、vis-network 图谱交互与日间/夜间双主题）。
- `eval/`：`sample_book.md`（测试书）、`dataset.json`（22 条 5 类黄金评测集）、`run_eval.py`（离线零成本 BM25/拒答评测 + 在线端到端评测）。

## 关键约束

1. **Windows 端口**：Ollama 默认 `21434`、Qdrant 默认 `16333`、Neo4j profile 宿主机映射 `17687`（避开 Windows Hyper-V 保留端口段与 Memgraph `7687` 冲突）。
2. **只读 Cypher**：`/cypher` 必须依次经过 `require_admin`、`assert_read_only_cypher` 与 `neo4j_client.run_read_cypher`（驱动层 `execute_read`），禁止退回 `session.run`。
3. **路径与安全边界**：Web 侧所有文档/入库路由必须调用 `resolve_book_path(name, strict_dir=True)`；所有出站测试地址必须经过 `validate_outbound_url`。
4. **测试隔离**：所有针对 `PUT /config`、`PUT /config/secrets` 或鉴权的测试必须 monkeypatch `config._CONFIG_YAML`、`config.PROJECT_ROOT`、`settings.admin_api_token`（必要时至 `tmp_path`），禁止污染真实配置文件。
