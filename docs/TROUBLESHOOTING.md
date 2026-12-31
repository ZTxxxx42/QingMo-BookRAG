# 故障排查指南（Troubleshooting）

本文档汇总 **青墨书斋（QingMo-BookRAG v1.2）** 在本地启动、Docker 部署、配置、书籍入库与问答过程中的常见问题与排查方法。

---

## 1. 服务启动、Windows 路径与端口冲突

### 1.1 Windows 报错 `error: uv trampoline failed to canonicalize script path`

**现象**：在 Windows PowerShell 中直接运行 `uvicorn ...` 或 `pytest ...` 时报错：
```text
error: uv trampoline failed to canonicalize script path
```

**原因**：项目位于包含中文字符的路径，或由 `uv` 创建的 `.venv` 虚拟环境曾被移动/复制，直接调用 `.venv\Scripts\uvicorn.exe` / `pytest.exe` 等封装可执行文件（trampoline）可能无法正确规范化脚本路径。

**解决**：统一改为通过 Python 解释器入口或 `-m` 模块方式启动，不要调用裸 `uvicorn.exe` / `pytest.exe`：
```powershell
# 推荐：直接通过 serve.py 启动（默认监听 http://127.0.0.1:8010）
python serve.py
# 或显式指定虚拟环境解释器：
.\.venv\Scripts\python.exe serve.py

# 开发热重载模式：
python -m uvicorn src.api:app --host 127.0.0.1 --port 8010 --reload

# 运行单元测试：
python -m pytest -v
```

### 1.2 启动报错 `ModuleNotFoundError`（缺少 `lightrag` / `networkx` / `nano_vectordb`）

**现象**：本地启动 `python serve.py` 时提示找不到 `lightrag`、`networkx` 或 `nano_vectordb`。

**解决**：确认已激活项目 `.venv` 并安装全部依赖，随后执行导入校验：
```powershell
# 安装依赖（pip 或 uv 均可）
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
# 若使用 uv：
uv pip install --python .\.venv\Scripts\python.exe -r requirements.txt

# 校验核心零容器依赖是否就绪（对应 PyPI 包：lightrag-hku、networkx、nano-vectordb）
.\.venv\Scripts\python.exe -c "import lightrag, networkx, nano_vectordb, fastapi, uvicorn; print('OK')"
```

### 1.3 默认端口 `8010` 冲突或 Windows Hyper-V 保留端口导致 Docker 映射失败

- **应用默认端口**：`python serve.py` 与 `docker compose up -d` 均统一使用 **`8010`**（`http://127.0.0.1:8010`）。若本地 `8010` 被占用，可临时指定其他端口：
  ```powershell
  $env:PORT="8020"; python serve.py
  # 或
  python -m uvicorn src.api:app --host 127.0.0.1 --port 8020 --reload
  ```
- **Hyper-V 保留端口**：启动可选容器时若提示 `ports are not available: bind: An attempt was made to access a socket in a way forbidden by its access permissions`（常见于 `6333`、`6334` 或 `11434`），`docker-compose.yml` 已默认规避常见冲突端口：
  - **Memgraph**（`--profile memgraph`）：`7687`
  - **Neo4j**（`--profile neo4j`）：宿主机映射 `17687:7687`（避免与 Memgraph 冲突）
  - **Qdrant**（`--profile qdrant`）：宿主机映射 `16333` / `16334`
  - **Ollama**（`--profile ollama`）：宿主机映射 `21434`
- 可通过以下命令查看本机保留端口区间：
  ```powershell
  netsh interface ipv4 show excludedportrange protocol=tcp
  ```

### 1.4 Docker 下配置文件误变成 `config.yaml/` 目录

**说明**：v1.2 已将 `docker-compose.yml` 改为挂载目录 `./.qingmo_config:/app/config` 并通过环境变量 `CONFIG_YAML_PATH=/app/config/config.yaml` 持久化配置，避免宿主机未预先创建 `config.yaml` 文件时 Docker 自动创建空目录。

若你从旧版本升级且项目根目录残留了被 Docker 误建的 `config.yaml/` 空目录，请先删除该空目录后再执行 `docker compose up -d`。

### 1.5 系统代理（Clash / FlClash）导致本地服务返回 502

**现象**：访问本地 Ollama、Docling 或图数据库时出现 `502 Bad Gateway` 或连接超时。

**解决**：
- `config.py` 启动时已自动设置 `NO_PROXY=localhost,127.0.0.1`。
- 若你使用局域网 IP（如 `192.168.x.x`）或容器网桥地址，请在代理软件的 `Bypass / 绕过列表` 中加入该网段，或在 `.env` 中显式补充 `NO_PROXY`。

---

## 2. 模型配置、鉴权与连通性

### 2.1 API Key 鉴权失败（401 / 403）或模型不存在（404）

**排查步骤**：
1. 打开 Web 界面进入 **`http://127.0.0.1:8010/settings`（配置中心）**。
2. 所有 API Key 均由用户自行填入，点击对应区块的 **「测试连通性」** 按钮可实时验证 Base URL、模型 ID 与密钥是否有效。
3. 确认下拉框所选模型与当前服务商匹配（例如 DeepSeek 官方端点对应 `deepseek-chat` / `deepseek-reasoner`，硅基流动 Embedding/Rerank 对应 `BAAI/bge-m3` / `BAAI/bge-reranker-v2-m3`）。
4. 保存后密钥仅写入项目根目录的本地 `.env`（已被 `.gitignore` 忽略），绝不会写入 `config.yaml` 或仓库。

### 2.2 接口返回 `401 Unauthorized`（开启了 `ADMIN_API_TOKEN`）

- 若 `.env` 中配置了 `ADMIN_API_TOKEN`，则配置修改、连通性测试、`/metrics/recent`、`/cypher` 与文档写接口均需鉴权。
- 在 `/settings` 顶部的「管理员访问令牌」填入对应令牌即可（仅保存于当前标签页 `sessionStorage`）；调用 API 时请携带 `X-Admin-Token: <token>` 或 `Authorization: Bearer <token>`。

### 2.3 切书或修改模型后配置未生效

- 在 `/settings` 点击 **「保存配置」** 会自动触发后端配置热重载（无需重启服务）。
- 若你手动编辑了 `.env` 文件，请重启后端进程（`python serve.py` 或 `docker compose restart app`）。
- **注意**：更换 **Embedding 模型**（尤其是向量维度变化时）后，已有书籍的向量索引与新模型不兼容，需重新入库该书籍。

---

## 3. 存储层（默认零容器 NetworkX / Memgraph / Neo4j / NanoVectorDB / Qdrant / SQLite）

### 3.1 默认零容器模式（`NetworkXStorage`）下调用 `/cypher` 返回 400

**现象**：在图谱页执行 Cypher 或调用 `POST /cypher` 时收到 HTTP `400` 提示当前为零容器本地 NetworkX 图谱模式，不支持 Cypher 查询。

**原因**：v1.2 默认存储栈为 `NetworkXStorage`（每书本地 GraphML）+ `NanoVectorDBStorage` + `SQLite WAL`，无需任何外部图数据库即可支持图谱统计（`/stats`）、高频实体（`/graph/top`）、子图探索（`/graph`）与单书删除，但本地 GraphML 不运行 Bolt/Cypher 引擎。

**解决（如需使用 Cypher）**：
- **轻量方案（Memgraph）**：
  ```bash
  docker compose --profile memgraph up -d
  ```
  在 `/settings` 将存储模式切为「轻量图库模式（`MemgraphStorage`）」，本地开发填 `bolt://localhost:7687`（Docker 容器内填 `bolt://memgraph:7687`）。
- **大书库方案（Neo4j）**：
  ```bash
  docker compose --profile neo4j up -d
  ```
  在 `/settings` 切为 `Neo4JStorage`，本地开发填 `bolt://localhost:17687`（Docker 容器内填 `bolt://neo4j:7687`），并填好 `NEO4J_USERNAME` 与 `NEO4J_PASSWORD`。

### 3.2 图谱面板为空或无法连接外部图数据库

- **默认 `NetworkXStorage` 模式**：入库一本书后会自动在 `rag_storage/<book>/graph_chunk_entity_relation.graphml` 生成图谱；未入库书籍时图谱为空属正常现象，无需启动任何图数据库容器。
- **Memgraph / Neo4j 模式**：
  - 检查对应 profile 容器是否已运行：`docker compose --profile memgraph ps` 或 `docker compose --profile neo4j ps`。
  - 核对 `NEO4J_URI` 端口（本机连 Memgraph 为 `7687`，连 Neo4j 为 `17687`；容器内分别使用 `bolt://memgraph:7687` 与 `bolt://neo4j:7687`）。

### 3.3 向量存储选择（NanoVectorDB vs Qdrant）

- 默认使用轻量级本地 **`NanoVectorDBStorage`**，无需额外容器，数据保存在 `rag_storage/<book>/` 下。
- 若藏书规模较大需切换到 **Qdrant**，请执行 `docker compose --profile qdrant up -d`，并在 `/settings` → 高级配置中设置 `VECTOR_STORAGE=QdrantVectorDBStorage` 与 `QDRANT_URL=http://localhost:16333`（容器内为 `http://qdrant:6333`）。

### 3.4 SQLite 状态库锁定（`database is locked`）

- 项目使用 SQLite WAL 模式持久化会话/任务（`sessions/app_state.db`）和每本书的 BM25 索引（`rag_storage/<book>/bm25.db`）。
- 请勿同时启动两个指向同一数据目录的后端进程；若异常断电残留 `-wal` / `-shm` 文件，确认无残留 Python 进程后重新启动即可自动恢复。

---

## 4. 文档解析与 OCR（Legacy / Docling / MinerU）

### 4.1 扫描版 PDF 提取内容为空或乱码

**原因**：默认的 `legacy`（`pypdf`）引擎仅提取 PDF 文本层，无法识别纯图片扫描页。

**解决**：
1. 在 `/settings` 中将 **PDF / OCR 解析引擎** 切换为 **`docling`** 或 **`mineru`**。
2. 若使用 `docling` 本地服务，可通过 Compose Profile 一键拉起：
   ```bash
   docker compose --profile docling up -d
   ```
   并在 `/settings` 填入 `DOCLING_ENDPOINT`（本地默认 `http://localhost:5001`，容器内 `http://docling:5001`）。
3. 若使用 `mineru`，填入云端或自建 `MINERU_ENDPOINT` 及对应密钥。

### 4.2 上传文件被拒绝（413 / 格式不支持）

- 默认单文件上限为 `100 MB`，可在 `config.yaml` 或 `.env` 中通过 `MAX_UPLOAD_SIZE_MB` 调整。
- 当前支持 `.txt`、`.md`、`.pdf`、`.epub`、`.docx` 格式；加密或损坏的 PDF 需先解密再上传。

---

## 5. 问答质量与快速自检

### 5.1 回答偏题或频繁触发拒答

- 项目启用了单次检索与校准 BM25 相关性硬阈值（`hard_refuse_threshold`）以减少幻觉。
- 若问题表述较口语化导致召回不足，可：
  1. 在界面勾选 **「深度检索补强」**，并在 `/settings` 确认 **Rerank** 与 **BM25 二跳检索补充（`ENABLE_BM25_SUPPLEMENT=true`）** 已开启。
  2. 在 `/settings` → **高级配置** 中适当调整 `hard_refuse_threshold`、`top_k` 或 `max_context_chars`。

### 5.2 快速自检命令

```powershell
# 1. 校验核心零容器依赖
python -c "import lightrag, networkx, nano_vectordb; print('OK')"

# 2. 运行完整单元测试套件（推荐 python -m 避免 Windows trampoline 报错）
python -m pytest -v

# 3. 运行零 API 成本离线评测
python eval/run_eval.py --mode offline --strict

# 4. 检查后端健康状态（默认端口 8010）
curl http://127.0.0.1:8010/health
```
