# 青墨书斋 · QingMo-BookRAG

将一整本书自动转化为可交互的**知识图谱 + 混合检索引擎**：基于 **LightRAG** 抽取实体与关系，结合**图谱推理 + 向量召回 + 章节感知本地 SQLite FTS5 BM25 二跳补强**，并提供一体化的阅读问答、知识图谱探索、可视化热更新配置中心、全链路可观测性与自动化评测体系。

## 核心特性（v1.1）

- **极简 2 容器默认架构**：默认仅需 `Memgraph`（轻量 C++ 内存图数据库，原生兼容 Bolt/Cypher）+ `app`（内置 `NanoVectorDB` 本地向量落盘与 `SQLite WAL` 状态/BM25 引擎），无需独立 GPU 即可开箱运行；大书库可按需启用 `Neo4j`（宿主机映射 `17687:7687` 避免与 Memgraph 冲突）、`Qdrant`、`Ollama`、`Docling` 等 Compose Profiles。
- **书籍感知 RAG 与防绕过拒答护栏**：
  - 自动提取章节标题与页码元数据，分块优先对齐段落与句子边界；
  - 端到端支持 `local / global / hybrid / mix / naive` 五种检索模式，支持 `max_context_chars` 上下文预算与证据去重；
  - BM25 采用基于 `term_coverage`（查询词覆盖率）校准的相关度评分，防止低相关伪命中绕过 `hard_refuse_threshold` 拒答护栏；
  - 回答附带含**章节、页码、来源标签（图谱 / BM25 / BM25·二跳）与原文摘录**的富引用溯源卡片。
- **配置分层与运行时热生效（Hot Reload）**：
  - 非敏感业务配置按 `config.yaml > 环境变量 > 默认值` 解析，用户在 `/settings` 界面保存模型、OCR、检索或存储设置后**立即内存热生效且重启后不会被 `.env` 旧值覆盖**（自动清空 `RagPool` 并重置远端 LLM/Rerank/Bolt 客户端，无需重启）；
  - 敏感密钥（`*_API_KEY`、`NEO4J_PASSWORD`、`QDRANT_API_KEY`、`ADMIN_API_TOKEN`）严格隔离于本地 `.env`（已被 `.gitignore` 忽略），绝不落盘到 `config.yaml` 或明文回传前端。
- **多人部署安全加固**：
  - 可选 `ADMIN_API_TOKEN` 鉴权（`X-Admin-Token` 或 `Authorization: Bearer <token>`）保护配置修改、连通性测试、`/metrics/recent`、`/cypher`、文档上传/入库/删除与实体/关系编辑；
  - 出站 URL 连通性测试内置 SSRF 防护（永久阻断云元数据网段，可选禁私网）；Web 入库接口严格校验 `data/books` 目录边界防路径遍历；只读 Cypher 拦截 `CALL` 与多语句 `;`；前端 Markdown 渲染统一经 `DOMPurify` 清洗防 XSS。
- **全链路可观测性与自动化评测**：
  - 纯 ASGI `X-Request-ID` 中间件串联请求头与滚动日志（不缓冲 SSE 流）；每次查询输出 `rewrite_ms / lightrag_ms / bm25_ms / ttft_ms / total_ms` 等分阶段耗时 `meta`，并通过 `GET /metrics/recent` 暴露最近查询追踪；
  - 内置零 API 成本离线评测与端到端在线评测脚本（`eval/run_eval.py`），量化 Recall@5、MRR、章节命中率、越界拒答准确率与延迟分布。
- **一书一图谱严格隔离**：每本书拥有独立的 LightRAG `workspace`、图谱标签、向量目录与 BM25 索引，单书刷新与删除互不干扰。

## 架构概览

```
书籍上传 (PDF / EPUB / DOCX / TXT / MD) ──▶ 严格 data/books 路径边界校验
        │
        ▼
  解析与章节切块 (loader.py: 章节/页码提取 + 句界分块 | pypdf / Docling / MinerU)
        │
        ▼
  graph_builder.py ──▶ LightRAG 实体关系抽取 + SQLite FTS5 BM25（含章节/页码）
        │
        ├── Graph Storage   Memgraph（默认 7687）/ Neo4j（--profile neo4j，宿主机 17687）
        ├── Vector Storage  NanoVectorDB（默认本地）/ Qdrant（--profile qdrant，16333）
        ├── BM25 & State    SQLite WAL（bm25.db + app_state.db 会话/任务）
        └── KV Storage      rag_storage/<book>/
        │
        ▼
  query.py ──▶ 单次检索复用 + 校准 BM25 补强 + 硬拒答护栏 + 上下文预算裁剪
        │
        ├──▶ SSE 流式输出 (queue / references[富引用] / token / refuse / meta / done)
        └──▶ observability.py (X-Request-ID 日志关联 + /metrics/recent 环形追踪)
```

## 快速开始

### 1. 准备环境与配置文件

```bash
git clone https://github.com/ZTxxxx42/QingMo-BookRAG.git
cd QingMo-BookRAG
cp .env.example .env
cp config.example.yaml config.yaml
```

> 无需手动编辑冗长配置：启动后端后打开 `http://127.0.0.1:8000/settings`，在下拉框里选择模型并填入你自己的 API Key，点一下「测试连通性」并保存即可**热生效**。

### 2. 启动基础服务（默认轻量 2 容器）

```bash
# 默认仅启动 Memgraph 图数据库 + 应用服务（端口 8010）
docker compose up -d

# 按需启用扩展服务（可任意组合）：
docker compose --profile neo4j up -d      # 切换为 Neo4j（宿主机 17687:7687，容器内 bolt://neo4j:7687）
docker compose --profile qdrant up -d     # 启用独立 Qdrant 向量服务（宿主机 16333）
docker compose --profile ollama up -d     # 启用本地 Ollama（宿主机 21434，需 NVIDIA GPU）
docker compose --profile docling up -d    # 启用 Docling 智能 PDF/OCR 服务（端口 5001）
```

### 3. 本地开发模式启动（推荐调试用）

```bash
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux / macOS:      source .venv/bin/activate

pip install -r requirements.txt
# 若仅用 Docker 跑图数据库：
docker compose up -d memgraph

uvicorn src.api:app --host 127.0.0.1 --port 8000 --reload
```

打开浏览器访问：
- 主工作台（对话问答 + 知识图谱）：`http://127.0.0.1:8000/`
- 可视化配置中心：`http://127.0.0.1:8000/settings`

### 4. 多人部署与安全配置（`ADMIN_API_TOKEN`）

本机单人使用时可将 `.env` 中的 `ADMIN_API_TOKEN` 留空（免鉴权模式）。对外或多人共享部署时，建议在 `.env` 中设置强随机令牌：

```bash
ADMIN_API_TOKEN=replace-with-a-strong-random-token
```

开启鉴权后：
- **受保护接口**：`PUT /config`、`PUT /config/secrets`、`POST /config/test-connection`、`GET /metrics/recent`、`POST /cypher`、文档上传/入库/刷新/删除以及实体/关系修改接口均要求携带请求头 `X-Admin-Token: <token>` 或 `Authorization: Bearer <token>`，未授权返回 `401`。
- **前端操作**：打开 `/settings` 顶部的「管理员访问令牌」输入一次即可（仅保存于当前浏览器标签页的 `sessionStorage`）。
- **出站测试策略**：如部署在公网云主机，建议在 `config.yaml` 或配置中心高级设置中将 `allow_private_test_urls` 设为 `false`，进一步阻止连通性测试访问内网地址（云元数据 IP 无论何种设置均永久阻断）。

### 5. CLI 常用命令

```bash
python main.py ingest --file data/books/your_book.pdf
python main.py query --question "书中的核心主线是什么？" --mode hybrid --book your_book.pdf
python main.py query --question "全书跨章节脉络总结" --mode mix --book your_book.pdf
python main.py documents list
python main.py stats --book your_book.pdf
python main.py cypher -c "MATCH (n) RETURN labels(n), count(*)"
```

## 检索模式说明

| 模式 | 适用场景 |
|------|----------|
| `hybrid` | 局部实体 + 全局主题融合（默认推荐） |
| `mix` | 图谱检索与向量原文深度融合（v1.1 端到端支持） |
| `local` | 针对具体人物、概念或细节片段提问 |
| `global` | 跨章节主题归纳与全书宏观概览 |
| `naive` | 纯文本分段向量检索，不走图推理 |

勾选界面中的 **「深度检索补强」**（`deep_search=true`）后，会在主检索之外叠加本地 SQLite FTS5 BM25 精确词项与二跳伪相关反馈召回，显著提升专有名词、精确数值与跨段落线索的命中率。

## 可观测性与排查接口

- **请求链路追踪**：每个 HTTP/SSE 响应均返回 `X-Request-ID` 响应头（支持上游透传），并在滚动日志 `logs/app.log` 中以 `[<request_id>]` 关联。
- **查询耗时与诊断元数据**：`/query` 响应体与 `/chat` SSE `meta` / `done` 事件包含 `rewrite_ms`、`lightrag_ms`、`bm25_ms`、`ttft_ms`、`total_ms`、`hit_chunks`、`bm25_hits`、`max_score`、`refused` 等字段。
- **近期追踪查询**：

```bash
curl -H "X-Admin-Token: <your-token>" "http://127.0.0.1:8000/metrics/recent?limit=20"
```

## 自动化评测（`eval/`）

仓库内置双语多章节测试书（[eval/sample_book.md](eval/sample_book.md)）与 22 条覆盖 5 类场景（事实细节、专有名词、多跳关联、跨章节综合、越界/对抗拒答）的黄金评测集（[eval/dataset.json](eval/dataset.json)）：

```bash
# 1. 离线模式（默认，零 LLM/Embedding API 成本，自动构建临时 BM25 索引）
#    输出 BM25 1-Hop vs 2-Hop Recall@5 / MRR / Chapter Hit Rate 与越界拒答准确率/误拒率
python eval/run_eval.py --mode offline

# 导出 JSON 报告并开启严格门禁（未达标返回非零退出码，适合 CI）
python eval/run_eval.py --mode offline --json-out eval/report_offline.json --strict

# 2. 在线端到端模式（需先将 eval/sample_book.md 入库）
python main.py ingest --file eval/sample_book.md
python eval/run_eval.py --mode online --book sample_book.md --query-mode hybrid --deep-search
```

## 运行单元测试

```bash
pip install -r requirements-dev.txt
pytest -v
```

## 目录结构

```
QingMo-BookRAG/
├── config.py                  # 分层配置单例（config.yaml > env > default）、密钥隔离与热更新辅助
├── config.example.yaml        # 非敏感业务配置模板
├── .env.example               # 密钥环境变量模板（含 ADMIN_API_TOKEN）
├── main.py                    # Click CLI 入口
├── serve.py                   # 带统一滚动日志的 Uvicorn 启动入口
├── docker-compose.yml         # 默认 2 容器 + 可选 profiles 编排
├── eval/
│   ├── sample_book.md         # 中英双语多章节测试书《青墨天文台档案：星海纪事》
│   ├── dataset.json           # 22 条 5 类黄金评测集（含对抗性越界拒答样本）
│   └── run_eval.py            # 离线 BM25/拒答评测 & 在线端到端评测脚本
├── src/
│   ├── api.py                 # FastAPI 应用装配、RequestIdMiddleware 与 lifespan 管理
│   ├── security.py            # ADMIN_API_TOKEN 鉴权、SSRF 校验与严格只读 Cypher 护栏
│   ├── observability.py       # 纯 ASGI X-Request-ID 中间件、日志过滤与最近追踪缓冲
│   ├── runtime.py             # 全局并发闸与 reload_runtime_state() 运行时热重载
│   ├── loader.py              # 章节/页码提取、句界分块与严格 DATA_DIR 路径校验
│   ├── bm25_index.py          # SQLite FTS5 章节感知 BM25（校准评分 + 二跳追查）
│   ├── db.py                  # SQLite WAL 连接与单次 Schema 初始化缓存
│   ├── neo4j_client.py        # 全局异步 Bolt 驱动 + 强制只读事务封装
│   ├── rag_pool.py            # 多书 LightRAG LRU 实例池（含异常回滚与全量失效）
│   ├── remote_models.py       # 远端 Embedding/Rerank 共享连接池与重置钩子
│   ├── graph_builder.py       # LightRAG 动态装配、OCR 路由与非阻塞入库
│   ├── query.py               # 单次检索、防绕过拒答护栏、上下文预算、富引用与追踪埋点
│   ├── session_store.py       # SQLite 多用户会话持久化
│   ├── task_store.py          # SQLite 异步导入任务持久化与重启恢复
│   └── routers/               # 模块化路由（query / sessions / documents / graph / config）
├── static/
│   ├── index.html             # 一体化工作台（对话 / 图谱 / 配置中心 / DOMPurify）
│   ├── app.css                # 青墨书斋视觉、富引用卡片与双主题样式
│   └── app.js                 # 前端交互、SSE 流式、vis-network 图谱、鉴权与热重载联动
├── docs/
│   ├── LOCAL_LLM_SETUP.md     # 本地 Ollama / llama.cpp / vLLM 部署指南
│   ├── TROUBLESHOOTING.md     # 常见问题与排错手册
│   └── RESTORE_V020.md        # 历史 v0.2.0 快照恢复说明
└── tests/                     # 自动化单元测试套件
```

## 延伸文档

- [本地模型推理部署指南（Ollama / llama.cpp / vLLM）](docs/LOCAL_LLM_SETUP.md)
- [常见问题与排错手册](docs/TROUBLESHOOTING.md)
- [v0.2.0 历史快照恢复说明](docs/RESTORE_V020.md)
