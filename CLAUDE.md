# CLAUDE.md

本文件为 AI 编程助手提供本仓库的架构约定、运行命令与关键约束。

## 项目定位

**书阁（Book Q&A Assistant）**：将一整本书（PDF / EPUB / DOCX / TXT / MD）转化为独立的知识图谱与混合检索库（LightRAG + 图数据库 + 本地/独立向量库 + SQLite FTS5 BM25 补强），通过 FastAPI（SSE 流式）与一体化 Web 前端提供问答、图谱探索和可视化模型/OCR/存储配置。

- **一书一图谱隔离**：LightRAG `workspace` = 书的 basename，隔离图数据库标签、向量命名空间、KV 目录（`rag_storage/<book>/`）与本地 BM25 库（`rag_storage/<book>/bm25.db`）。设计上不做跨书合并。
- **默认轻量收敛栈**：默认 `MemgraphStorage` + `NanoVectorDBStorage` + `SQLite WAL`（仅 2 个容器：`memgraph` + `app`）；`Neo4JStorage`、`QdrantVectorDBStorage`、`Ollama`、`Docling` 作为可选 Compose `profiles` 与配置中心选项按需启用。
- **密钥隔离原则**：所有 API Key 与密码统一由用户在 `/settings` 填写并仅写入本地 `.env`（gitignored），绝不落盘到 `config.yaml` 或提交到仓库。

## 常用命令

```bash
# 运行全部单元测试（无需外部图库或 LLM，依赖 .venv 中的 pytest）
pytest -v

# 启动后端（默认 8000，若被占用可用 8010）
uvicorn src.api:app --host 127.0.0.1 --port 8000 --reload

# 启动基础容器（默认仅 memgraph + app）
docker compose up -d
# 按需启用扩展服务
docker compose --profile neo4j --profile qdrant --profile ollama --profile docling up -d

# CLI
python main.py ingest --file data/books/sample.pdf [--max-chunks N]
python main.py query --question "..." --mode hybrid --book sample.pdf
python main.py stats [--book sample.pdf]
```

## 模块架构

- `config.py`：单一 `Settings` dataclass，优先级 `环境变量 (.env) > config.yaml > 默认值`；提供 `get_config_snapshot()`（脱敏 `***` + `secret_status`）、`save_config_updates()`（仅非敏感字段）与 `save_secret_updates()`（白名单密钥写回 `.env`）。import 时自动设置 `NO_PROXY=localhost,127.0.0.1`。
- `src/api.py`：FastAPI 装配入口（`lifespan` 初始化 SQLite、恢复中断任务、启动并发闸与 `RagPool`），挂载 `/static`、`/`、`/settings` 与 5 个业务路由模块。
- `src/routers/`：
  - `query.py`：`/query` 与 `/chat`（SSE 流式、心跳、排队可见化、`deep_search`）。
  - `sessions.py`：`/sessions` 多用户 CRUD（按 `user_id` 隔离，越权返回 404）。
  - `documents.py`：`/documents/upload`（流式上传 + 文件名/大小校验）、`/ingest`、`/documents/*`、`/tasks/*`、实体/关系维护。
  - `graph.py`：`/stats`、`/graph`、`/graph/top`、`/cypher`（关键字预检 + 驱动层强制只读事务双重防护）。
  - `config.py`：`/health`、`/config`、`/config/presets`（2026 现役模型预设）、`/config/secrets`、`/config/test-connection`。
- `src/neo4j_client.py`：全局异步 Bolt 驱动单例（兼容 Memgraph 与 Neo4j），默认通过 `session.execute_read` 强制只读事务。
- `src/db.py`、`src/session_store.py`、`src/task_store.py`：SQLite WAL 持久化，校验 `session_id` 正则白名单防止路径穿越，服务启动时自动将上次中断的导入任务标记为 `failed`。
- `src/bm25_index.py`：SQLite FTS5 中英双语 BM25 索引 + 确定性保序二跳伪相关反馈（`iterative_bm25_search`）。
- `src/graph_builder.py`：按 `settings.graph_storage` / `vector_storage` / `pdf_parser_engine` 动态装配 LightRAG；入库后自动同步构建本地 BM25 索引。
- `src/query.py`：单次检索复用（消除重复检索）、`hard_refuse_threshold` 真正生效、可选 BM25 证据补强。
- `static/index.html`、`static/app.css`、`static/app.js`：一体化「青墨书斋」前端（对话问答 / vis-network 知识图谱 / 下拉快选配置中心 + 折叠高级配置，日间/夜间双主题）。

## 关键约束

1. **Windows 端口**：Ollama 默认 `21434`、Qdrant 默认 `16333`（避开 Windows Hyper-V 保留端口段 `11434` / `6333`）。
2. **只读 Cypher**：`/cypher` 与 `src/graph_view.py` 必须走 `neo4j_client.run_read_cypher`（驱动层 `execute_read`），禁止退回 `session.run`。
3. **测试隔离**：所有针对 `PUT /config` 与 `PUT /config/secrets` 的测试必须 monkeypatch `config._CONFIG_YAML` 和 `config.PROJECT_ROOT` 至 `tmp_path`，禁止污染真实配置文件。
