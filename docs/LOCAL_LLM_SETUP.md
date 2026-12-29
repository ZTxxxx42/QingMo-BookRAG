# 本地模型部署与接入指南（2026）

本指南介绍如何将 **Book Q&A Assistant** 接入本地运行的推理引擎，覆盖 **Ollama**、**llama.cpp (`llama-server`)** 以及 **vLLM / SGLang**，适合隐私敏感、离线阅读或降低长书抽取成本的场景。

---

## 1. 推荐本地模型组合

| 用途 | 推荐模型 | 显存 / 内存参考 | 说明 |
| --- | --- | --- | --- |
| 对话与图谱抽取 (LLM) | `qwen3:8b` / `qwen3:14b` | 8 GB / 12 GB VRAM | 中英双语能力均衡，结构化 JSON 输出稳定 |
| 轻量快速测试 (LLM) | `qwen3:4b` | 4–6 GB VRAM | 笔记本核显或纯 CPU 也可流畅体验 |
| 本地向量 (Embedding) | `bge-m3` / `nomic-embed-text` | 1–2 GB | 配合 Ollama 或 OpenAI 兼容端点使用 |
| 本地重排 (Rerank) | `Qwen3-Reranker-8B` (vLLM/SGLang) | 8 GB+ | 若本机显存紧张，建议在 `/settings` 中使用云端 Rerank 或关闭 |

> **混合架构提示**：常见的高性价比方案是 **「本地 Ollama 跑主模型 + 云端低价 Embedding/Rerank」** 或 **「云端 `deepseek-flash` 跑实体抽取 + 本地模型跑日常问答」**。项目支持 LLM、Embedding、Rerank 各自独立配置端点与密钥。

---

## 2. 方式一：Ollama（最简单）

### 2.1 本机安装 Ollama

1. 从 [ollama.com](https://ollama.com/) 安装并启动 Ollama（默认监听 `http://localhost:11434`）。
2. 拉取推荐模型：

```bash
ollama pull qwen3:8b
```

### 2.2 通过 Docker Compose 启动（可选 Profile）

仓库内置了 `ollama` Compose Profile，且针对 **Windows Hyper-V 保留端口** 将宿主机端口映射为 `21434`（避免与系统保留的 `11434` 冲突）：

```bash
docker compose --profile ollama up -d
docker exec -it book-qa-ollama ollama pull qwen3:8b
```

### 2.3 在配置中心启用

打开 Web 界面进入 **`/settings`（配置中心）**：

1. 在 **主模型（LLM）** 下拉框中直接选择预设 **`Qwen3 8B (Ollama 本地)`**（或选「自定义」填入你拉取的模型名）。
2. 确认 **Base URL**：
   - 本机原生 Ollama：`http://localhost:11434/v1`
   - Docker Compose `--profile ollama`：`http://localhost:21434/v1`（若 `app` 也在容器内则填 `http://ollama:11434/v1`）
3. **API Key** 填任意非空占位值（如 `ollama`）或留空。
4. 点击 **「测试连接」** 验证通过后点击 **「保存配置」**，配置会自动写入本地 `.env` 并热重载。

---

## 3. 方式二：llama.cpp (`llama-server`)

适合 Apple Silicon / 消费级显卡 / CPU 精细控制量化精度（GGUF）与上下文长度：

```bash
llama-server \
  -m /path/to/Qwen3-8B-Q4_K_M.gguf \
  --host 127.0.0.1 \
  --port 8080 \
  --ctx-size 16384 \
  --parallel 2
```

在 `/settings` 中选择「自定义」并填写：
- **Base URL**：`http://127.0.0.1:8080/v1`
- **Model**：`qwen3-8b`（或服务返回的实际模型 ID）
- **API Key**：`local`

---

## 4. 方式三：vLLM / SGLang（高并发抽取推荐）

当你拥有 NVIDIA 独立显卡（16 GB+ VRAM）且需要批量入库多本长篇书籍时，推荐使用 vLLM 或 SGLang 提供 OpenAI 兼容的高吞吐服务：

```bash
# vLLM 示例
vllm serve Qwen/Qwen3-8B-Instruct \
  --host 127.0.0.1 \
  --port 8001 \
  --max-model-len 16384 \
  --gpu-memory-utilization 0.85
```

在 `/settings` 中填写 `http://127.0.0.1:8001/v1` 与对应模型名，并在 **高级配置** 中适当调高 `LLM_MAX_ASYNC`（如 `4`–`8`）以提升建图吞吐。

---

## 5. 常见问题速查

- **本地代理导致 502 Bad Gateway**：若开启了 Clash / FlClash 等系统代理，请勿拦截回环地址。项目 `config.py` 已自动注入 `NO_PROXY=localhost,127.0.0.1`，但若使用自定义局域网 IP（如 `192.168.x.x`），需将其加入系统代理的绕过列表。
- **Windows 绑定 `11434` 报权限错误**：Hyper-V / WSL2 常保留 `11434` 端口段，请改用 Compose 内置的 `21434` 映射端口或通过 `OLLAMA_HOST=127.0.0.1:21434` 改端口启动。
- **知识图谱抽取变慢或超时**：本地 8B 模型并发建图时，建议在 `/settings` → **高级配置** 中将 `LLM_MAX_ASYNC` 设为 `1` 或 `2`，避免显存排队触发超时。
