# 书阁 · Book Q&A Assistant

将一整本书自动转化为可交互的**知识图谱 + 混合检索引擎**：基于 **LightRAG** 抽取实体与关系，结合**图谱推理 + 向量召回 + 本地 SQLite FTS5 BM25 二跳补强**，并提供一体化的阅读问答、知识图谱探索与可视化配置中心。

## 核心特性

- **极简 2 容器默认架构**：默认仅需 `Memgraph`（轻量 C++ 内存图数据库，原生兼容 Bolt/Cypher）+ `app`（内置 `NanoVectorDB` 本地向量落盘与 `SQLite WAL` 状态/BM25 引擎），无需独立 GPU 即可开箱运行；大书库可一键切换 `Neo4j`、`Qdrant`、`Ollama`、`Docling` 可选 Compose Profiles。
- **一体化「青墨书斋」前端**：单页集成**对话问答**（SSE 流式、Markdown 渲染、原文出处溯源、SAG 深度检索补强）、**知识图谱探索**（交互式节点关系图、点击实体一键追问、只读 Cypher 控制台）与 **日间/夜间双主题**，支持浏览器拖拽上传 `PDF / EPUB / DOCX / TXT / MD`。
- **极简可视化配置中心（`/settings`）**：所有模型（抽取 LLM、问答 LLM、Embedding、Rerank）、PDF/OCR 解析引擎（`pypdf` / `Docling` / `MinerU`）与存储组合均通过**下拉框快选**，内置实时**连通性测试**；复杂参数收进默认折叠的「高级配置」。
- **密钥本地隔离**：所有 API Key 与数据库密码统一由用户在配置界面自行填写，仅保存至本机 `.env`（已被 `.gitignore` 忽略），绝不写入 `config.yaml` 或明文回传前端。
- **一书一图谱严格隔离**：每本书拥有独立的 LightRAG `workspace`、图谱标签、向量目录与 BM25 索引，单书刷新与删除互不干扰。

## 架构概览

```
书籍上传 (PDF / EPUB / DOCX / TXT / MD)
        │
        ▼
  解析路由 (本地 pypdf / Docling VLM+OCR / MinerU)
        │
        ▼
  graph_builder.py ──▶ LightRAG 实体关系抽取 + BM25 FTS5 建索引
        │
        ├── Graph Storage   Memgraph（默认）/ Neo4j（按需扩展）
        ├── Vector Storage  NanoVectorDB（默认本地）/ Qdrant（按需扩展）
        ├── BM25 & State    SQLite WAL（bm25.db + app_state.db 会话/任务）
        └── KV Storage      rag_storage/<book>/
        │
        ▼
  query.py ──▶ 单次检索复用 + 硬拒答护栏 + 可选 BM25 二跳补强 ──▶ SSE 流式问答
```

## 快速开始

### 1. 准备环境与配置文件

```bash
git clone https://github.com/ZTxxxx42/Book-Q-A-Assistant.git
cd Book-Q-A-Assistant
cp .env.example .env
```

> 无需手动编辑冗长配置：启动后端后打开 `http://127.0.0.1:8000/settings`，在下拉框里选择模型并填入你自己的 API Key，点一下「测试连通性」即可保存生效。

### 2. 启动基础服务（默认轻量 2 容器）

```bash
# 默认仅启动 Memgraph 图数据库 + 应用服务
docker compose up -d

# 按需启用扩展服务（可任意组合）：
docker compose --profile neo4j up -d      # 切换为 Neo4j（超大书库）
docker compose --profile qdrant up -d     # 启用独立 Qdrant 向量服务
docker compose --profile ollama up -d     # 启用本地 Ollama（需 NVIDIA GPU）
docker compose --profile docling up -d    # 启用 Docling 智能 PDF/OCR 服务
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

### 4. CLI 常用命令

```bash
python main.py ingest --file data/books/your_book.pdf
python main.py query --question "书中的核心主线是什么？" --mode hybrid --book your_book.pdf
python main.py stats --book your_book.pdf
python main.py cypher -c "MATCH (n) RETURN labels(n), count(*)"
```

## 检索模式说明

| 模式 | 适用场景 |
|------|----------|
| `hybrid` | 局部实体 + 全局主题融合（默认推荐） |
| `mix` | 图谱与向量深度融合 |
| `local` | 针对具体人物、概念或细节片段提问 |
| `global` | 跨章节主题归纳与全书宏观概览 |
| `naive` | 纯文本分段向量检索，不走图推理 |

勾选界面中的 **「深度检索补强」**（`deep_search=true`）后，会在主检索之外叠加本地 SQLite FTS5 BM25 精确词项与二跳伪相关反馈召回，显著提升专有名词与冷门细节的命中率。

## 运行测试

```bash
pip install -r requirements-dev.txt
pytest -v
```

## 目录结构

```
Book-Q-A-Assistant/
├── config.py                  # 配置单例、分组快照与 .env 密钥安全写入
├── main.py                    # Click CLI 入口
├── serve.py                   # 带统一滚动日志的 Uvicorn 启动入口
├── docker-compose.yml         # 默认 2 容器 + 可选 profiles 编排
├── src/
│   ├── api.py                 # FastAPI 应用装配与 lifespan 管理
│   ├── db.py                  # SQLite WAL 连接与表初始化
│   ├── bm25_index.py          # 本地 FTS5 中英 BM25 与二跳检索
│   ├── neo4j_client.py        # 全局异步 Bolt 驱动 + 强制只读事务封装
│   ├── graph_builder.py       # LightRAG 装配、存储/OCR 路由与入库
│   ├── query.py               # 单次检索、硬拒答护栏、改写与 SSE 流式问答
│   ├── session_store.py       # SQLite 多用户会话持久化
│   ├── task_store.py          # SQLite 异步导入任务持久化与重启恢复
│   ├── routers/               # 模块化路由（query / sessions / documents / graph / config）
│   └── ...
├── static/
│   ├── index.html             # 一体化工作台（对话 / 图谱 / 配置中心）
│   ├── app.css                # 青墨书斋视觉与双主题样式
│   └── app.js                 # 前端交互、SSE 流式、vis-network 图谱与配置联动
├── docs/
│   ├── LOCAL_LLM_SETUP.md     # 本地 Ollama / llama.cpp / vLLM 部署指南
│   ├── TROUBLESHOOTING.md     # 常见问题与排错手册
│   └── RESTORE_V020.md        # 历史 v0.2.0 快照恢复说明
└── tests/                     # 自动化测试套件
```

## 延伸文档

- [本地模型推理部署指南（Ollama / llama.cpp / vLLM）](docs/LOCAL_LLM_SETUP.md)
- [常见问题与排错手册](docs/TROUBLESHOOTING.md)
- [v0.2.0 历史快照恢复说明](docs/RESTORE_V020.md)
