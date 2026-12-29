# 故障排查指南（Troubleshooting）

本文档汇总 **Book Q&A Assistant** 在部署、配置、书籍入库与问答过程中的常见问题与排查方法。

---

## 1. 服务启动与端口冲突（Windows 常见）

### 1.1 Windows Hyper-V 保留端口导致 Docker 映射失败

**现象**：启动 `docker compose` 时提示 `ports are not available: bind: An attempt was made to access a socket in a way forbidden by its access permissions`，常见于 `6333`、`6334` 或 `11434`。

**原因**：Windows 开启 Hyper-V / WSL2 后会动态保留部分高位端口段。

**解决**：
- 仓库 `docker-compose.yml` 已默认规避常见冲突端口：
  - **Qdrant**（`--profile qdrant`）映射至宿主机 `16333` / `16334`
  - **Ollama**（`--profile ollama`）映射至宿主机 `21434`
- 可通过以下命令检查本机保留端口区间：
  ```powershell
  netsh interface ipv4 show excludedportrange protocol=tcp
  ```

### 1.2 系统代理（Clash / FlClash）导致本地服务返回 502

**现象**：访问本地 Ollama、Docling 或图数据库时出现 `502 Bad Gateway` 或连接超时。

**解决**：
- `config.py` 启动时已自动设置 `NO_PROXY=localhost,127.0.0.1`。
- 若你使用局域网 IP（如 `192.168.x.x`）或容器网桥地址，请在代理软件的 `Bypass / 绕过列表` 中加入该网段，或在 `.env` 中显式补充 `NO_PROXY`。

---

## 2. 模型配置与连通性

### 2.1 API Key 鉴权失败（401 / 403）或模型不存在（404）

**排查步骤**：
1. 打开 Web 界面进入 **`/settings`（配置中心）**。
2. 所有 API Key 均由用户自行填入，点击对应区块的 **「测试连接」** 按钮可实时验证 Base URL、模型 ID 与密钥是否有效。
3. 确认下拉框所选模型与当前服务商匹配（例如 DeepSeek 官方端点对应 `deepseek-flash` / `deepseek-v4-pro`，硅基流动等聚合商需确认具体模型路径前缀）。
4. 保存后密钥仅写入项目根目录的本地 `.env`（已被 `.gitignore` 忽略），不会写入仓库。

### 2.2 切书或修改模型后配置未生效

- 在 `/settings` 点击 **「保存配置」** 会自动触发后端配置热重载。
- 若你手动编辑了 `.env` 文件，请重启后端进程（`python main.py serve` 或 `docker compose restart app`）。
- **注意**：更换 **Embedding 模型**（尤其是维度变化时）后，已有书籍的向量索引与新模型不兼容，需重新入库该书籍或新建工作区。

---

## 3. 存储层（Memgraph / Neo4j / NanoVectorDB / Qdrant / SQLite）

### 3.1 图谱面板为空或提示无法连接图数据库

**默认栈（Memgraph）**：
- 确认 Memgraph 容器已运行且 Bolt 端口 `7687` 可达：
  ```bash
  docker compose ps
  ```
- 检查 `.env` 中的 `GRAPH_STORAGE=MemgraphStorage` 以及 `NEO4J_URI=bolt://localhost:7687`（容器内运行时为 `bolt://memgraph:7687`）。

**切换到 Neo4j（可选 Profile）**：
- 使用 `docker compose --profile neo4j up -d` 启动，并在 `/settings` → **高级配置** 中将图存储切换为 `Neo4jStorage`，同时填好 `NEO4J_USERNAME` 与 `NEO4J_PASSWORD`。

### 3.2 向量存储选择（NanoVectorDB vs Qdrant）

- 默认使用轻量级本地 **`NanoVectorDBStorage`**，无需额外容器，数据保存在 `data/<workspace>/` 下。
- 若藏书规模较大需切换到 **Qdrant**，请使用 `docker compose --profile qdrant up -d`，并在高级配置中设置 `VECTOR_STORAGE=QdrantVectorDBStorage` 与 `QDRANT_URL=http://localhost:16333`。

### 3.3 SQLite 状态库锁定（`database is locked`）

- 项目使用 SQLite WAL 模式持久化会话、任务（`data/app_state.db`）和每本书的 BM25 索引（`data/<workspace>/bm25.db`）。
- 请勿同时启动两个指向同一 `data/` 目录的后端进程；若异常断电残留 `-wal` / `-shm` 文件，确保无残留 Python 进程后重新启动即可自动恢复。

---

## 4. 文档解析与 OCR（Legacy / Docling / MinerU）

### 4.1 扫描版 PDF 提取内容为空或乱码

**原因**：默认的 `legacy`（`pypdf`）引擎仅提取 PDF 文本层，无法识别纯图片扫描页。

**解决**：
1. 在 `/settings` 中将 **文档解析 / OCR 引擎** 切换为 **`docling`** 或 **`mineru`**。
2. 若使用 `docling` 本地服务，可通过 Compose Profile 一键拉起：
   ```bash
   docker compose --profile docling up -d
   ```
   并在 `/settings` 填入 `DOCLING_API_URL`（默认 `http://localhost:5001`）。
3. 若使用 `mineru`，填入云端或自建 `MINERU_API_URL` 及对应密钥。

### 4.2 上传文件被拒绝（413 / 格式不支持）

- 默认单文件上限为 `50 MB`，可在 `.env` 中通过 `MAX_UPLOAD_SIZE_MB` 调整。
- 当前支持 `.txt`、`.md`、`.pdf`、`.epub` 格式；加密或损坏的 PDF 需先解密再上传。

---

## 5. 问答质量与检索调试

### 5.1 回答偏题或频繁触发拒答

- 项目启用了单次检索与相关性硬阈值（`hard_refuse_threshold`）以减少幻觉。
- 若问题表述较口语化导致召回不足，可：
  1. 在 `/settings` 确认 **Rerank** 与 **BM25 二跳检索补充（`ENABLE_BM25_SUPPLEMENT=true`）** 已开启。
  2. 在 `/settings` → **高级配置** 中适当放宽相关检索阈值或增加 `top_k`。

### 5.2 快速自检命令

```bash
# 运行完整单元测试套件
pytest -v

# 检查后端健康状态
curl http://localhost:8000/health
```
