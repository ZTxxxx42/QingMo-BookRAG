/* 书阁 · Book Q&A Assistant 前端主控逻辑 */
(() => {
  const $ = (id) => document.getElementById(id);
  const API = "";

  // ===== 状态 =====
  const state = {
    userId: localStorage.getItem("bookqa_uid") || (() => {
      const id = "u_" + Math.random().toString(36).slice(2, 10);
      localStorage.setItem("bookqa_uid", id);
      return id;
    })(),
    view: "chat",
    books: [],
    activeBook: null,
    sessions: [],
    activeSessionId: null,
    messages: [],
    streaming: false,
    presets: null,
    configValues: {},
    secretStatus: {},
    network: null,
    selectedNode: null,
  };

  // ===== 工具函数 =====
  function toast(msg, kind = "") {
    const el = $("toast");
    el.textContent = msg;
    el.className = "toast show" + (kind ? " " + kind : "");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.remove("show"), 3200);
  }

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function renderMd(text) {
    if (window.marked && typeof window.marked.parse === "function") {
      return window.marked.parse(text || "");
    }
    return escapeHtml(text || "").replace(/\n/g, "<br>");
  }

  function setVal(id, v) {
    const el = $(id);
    if (!el) return;
    el.value = v === null || v === undefined ? "" : String(v);
  }

  function getVal(id) {
    const el = $(id);
    return el ? el.value.trim() : "";
  }

  // ===== 主题切换 =====
  function initTheme() {
    const saved = localStorage.getItem("bookqa_theme") || "light";
    document.documentElement.setAttribute("data-theme", saved);
    $("btn-theme").onclick = () => {
      const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      localStorage.setItem("bookqa_theme", next);
    };
  }

  // ===== 视图切换 =====
  function switchView(view, pushUrl = true) {
    state.view = view;
    document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
    const target = $("view-" + view);
    if (target) target.classList.add("active");

    document.querySelectorAll(".view-tab").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === view);
    });
    $("btn-open-settings").classList.toggle("active", view === "settings");
    $("sidebar").classList.remove("open");

    if (pushUrl && window.history && window.history.replaceState) {
      const url = view === "settings" ? "/settings" : "/";
      if (window.location.pathname !== url) {
        window.history.replaceState({}, "", url);
      }
    }

    if (view === "graph" && state.activeBook) {
      loadTopGraph();
    }
    if (view === "settings" && !state.presets) {
      loadSettingsData();
    }
  }

  // ===== 书库与上传 =====
  async function loadBooks() {
    try {
      const res = await fetch(API + "/documents");
      const data = await res.json();
      state.books = Array.isArray(data) ? data : [];
      renderBooks();
      if (!state.activeBook && state.books.length) {
        selectBook(state.books[0].book || state.books[0].workspace || state.books[0].name);
      }
    } catch (e) {
      $("book-list").innerHTML = `<li class="side-empty">加载书库失败</li>`;
    }
  }

  function bookNameOf(item) {
    return item.book || item.workspace || item.file_name || item.name || String(item);
  }

  function renderBooks() {
    const ul = $("book-list");
    if (!state.books.length) {
      ul.innerHTML = `<li class="side-empty">暂无书籍，拖入上方区域导入</li>`;
      return;
    }
    ul.innerHTML = "";
    for (const item of state.books) {
      const name = bookNameOf(item);
      const li = document.createElement("li");
      li.className = "side-item" + (state.activeBook === name ? " active" : "");
      li.innerHTML = `
        <span class="side-item-name" title="${escapeHtml(name)}">${escapeHtml(name)}</span>
        <button class="side-item-del" title="删除此书">删除</button>
      `;
      li.onclick = (e) => {
        if (e.target.closest(".side-item-del")) return;
        selectBook(name);
      };
      li.querySelector(".side-item-del").onclick = async (e) => {
        e.stopPropagation();
        if (!confirm(`确定删除《${name}》及其知识图谱和索引吗？`)) return;
        const r = await fetch(API + "/documents/" + encodeURIComponent(name), { method: "DELETE" });
        if (r.ok) {
          toast(`已删除《${name}》`, "ok");
          if (state.activeBook === name) {
            state.activeBook = null;
            $("active-book-title").textContent = "尚未选择书籍";
            $("active-book-stat").textContent = "";
          }
          await loadBooks();
        } else {
          toast("删除失败", "err");
        }
      };
      ul.appendChild(li);
    }
  }

  async function selectBook(name) {
    state.activeBook = name;
    $("active-book-title").textContent = name;
    renderBooks();
    loadBookStats(name);
    await loadSessions();
    if (state.view === "graph") loadTopGraph();
  }

  async function loadBookStats(book) {
    try {
      const r = await fetch(API + "/stats?book=" + encodeURIComponent(book));
      if (!r.ok) { $("active-book-stat").textContent = ""; return; }
      const d = await r.json();
      $("active-book-stat").textContent = `${d.entities ?? 0} 实体 · ${d.relations ?? 0} 关系`;
    } catch {
      $("active-book-stat").textContent = "";
    }
  }

  function initUpload() {
    const box = $("upload-box");
    const input = $("upload-input");
    box.onclick = () => input.click();
    box.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") input.click(); };
    box.ondragover = (e) => { e.preventDefault(); box.classList.add("drag"); };
    box.ondragleave = () => box.classList.remove("drag");
    box.ondrop = (e) => {
      e.preventDefault();
      box.classList.remove("drag");
      if (e.dataTransfer.files[0]) uploadFile(e.dataTransfer.files[0]);
    };
    input.onchange = () => {
      if (input.files[0]) uploadFile(input.files[0]);
      input.value = "";
    };
  }

  async function uploadFile(file) {
    const banner = $("task-banner");
    banner.style.display = "block";
    banner.className = "task-banner";
    banner.textContent = `正在上传《${file.name}》…`;

    const fd = new FormData();
    fd.append("file", file);
    fd.append("auto_ingest", "true");

    try {
      const r = await fetch(API + "/documents/upload", { method: "POST", body: fd });
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || "上传失败");
      banner.textContent = `已上传，正在抽取知识图谱…`;
      if (d.task_id) pollTask(d.task_id, d.filename || file.name);
      else loadBooks();
    } catch (e) {
      banner.className = "task-banner err";
      banner.textContent = `上传失败：${e.message}`;
    }
  }

  async function pollTask(taskId, filename) {
    const banner = $("task-banner");
    const timer = setInterval(async () => {
      try {
        const r = await fetch(API + "/tasks/" + encodeURIComponent(taskId));
        if (!r.ok) return;
        const t = await r.json();
        if (t.status === "done" || t.status === "completed") {
          clearInterval(timer);
          banner.className = "task-banner ok";
          banner.textContent = `《${filename}》入库完成`;
          await loadBooks();
          setTimeout(() => { banner.style.display = "none"; }, 5000);
        } else if (t.status === "failed" || t.status === "error") {
          clearInterval(timer);
          banner.className = "task-banner err";
          banner.textContent = `《${filename}》导入失败：${t.error || "请检查模型密钥与配置"}`;
        } else {
          banner.textContent = `正在解析《${filename}》(${t.status})…`;
        }
      } catch {
        clearInterval(timer);
      }
    }, 2500);
  }

  // ===== 会话与对话 =====
  async function loadSessions() {
    try {
      const r = await fetch(API + "/sessions?user_id=" + encodeURIComponent(state.userId));
      const all = await r.json();
      state.sessions = (Array.isArray(all) ? all : []).filter(
        (s) => !state.activeBook || s.book === state.activeBook
      );
      renderSessions();
    } catch {
      $("session-list").innerHTML = `<li class="side-empty">加载会话失败</li>`;
    }
  }

  function renderSessions() {
    const ul = $("session-list");
    if (!state.sessions.length) {
      ul.innerHTML = `<li class="side-empty">当前书籍暂无历史对话</li>`;
      return;
    }
    ul.innerHTML = "";
    for (const s of state.sessions) {
      const li = document.createElement("li");
      li.className = "side-item" + (state.activeSessionId === s.session_id ? " active" : "");
      const title = s.title || "未命名对话";
      li.innerHTML = `
        <span class="side-item-name" title="${escapeHtml(title)}">${escapeHtml(title)}</span>
        <button class="side-item-del" title="删除对话">删除</button>
      `;
      li.onclick = (e) => {
        if (e.target.closest(".side-item-del")) return;
        openSession(s.session_id);
      };
      li.querySelector(".side-item-del").onclick = async (e) => {
        e.stopPropagation();
        await fetch(
          `${API}/sessions/${encodeURIComponent(s.session_id)}?user_id=${encodeURIComponent(state.userId)}`,
          { method: "DELETE" }
        );
        if (state.activeSessionId === s.session_id) {
          state.activeSessionId = null;
          state.messages = [];
          renderMessages();
        }
        loadSessions();
      };
      ul.appendChild(li);
    }
  }

  async function openSession(sessionId) {
    const r = await fetch(
      `${API}/sessions/${encodeURIComponent(sessionId)}?user_id=${encodeURIComponent(state.userId)}`
    );
    if (!r.ok) return;
    const s = await r.json();
    state.activeSessionId = s.session_id;
    state.messages = s.messages || [];
    renderSessions();
    renderMessages();
    switchView("chat");
  }

  async function createSessionIfNeeded() {
    if (state.activeSessionId) return state.activeSessionId;
    if (!state.activeBook) return null;
    const r = await fetch(API + "/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        user_id: state.userId,
        book: state.activeBook,
        mode: $("chat-mode").value,
      }),
    });
    if (!r.ok) return null;
    const s = await r.json();
    state.activeSessionId = s.session_id;
    await loadSessions();
    return s.session_id;
  }

  function renderMessages() {
    const box = $("chat-messages");
    const welcome = $("chat-welcome");
    if (!state.messages.length) {
      box.innerHTML = "";
      box.appendChild(welcome);
      welcome.style.display = "block";
      return;
    }
    welcome.style.display = "none";
    box.innerHTML = "";
    for (const m of state.messages) {
      box.appendChild(buildMessageNode(m));
    }
    const scroll = $("chat-scroll");
    scroll.scrollTop = scroll.scrollHeight;
  }

  function buildMessageNode(m) {
    const wrap = document.createElement("div");
    wrap.className = "msg " + m.role;
    const bubble = document.createElement("div");
    bubble.className = "bubble";
    if (m.role === "user") {
      bubble.textContent = m.content;
    } else {
      bubble.innerHTML = renderMd(m.content || "…");
      if (m.refs && m.refs.length) {
        const det = document.createElement("details");
        det.className = "refs-box";
        det.innerHTML = `<summary>原文与图谱引用（${m.refs.length} 条）</summary><ul>${m.refs
          .map((r) => `<li>${escapeHtml(typeof r === "string" ? r : r.file_path || r.reference_id || JSON.stringify(r))}</li>`)
          .join("")}</ul>`;
        bubble.appendChild(det);
      }
    }
    wrap.appendChild(bubble);
    return wrap;
  }

  async function sendChat(textOverride) {
    if (state.streaming) return;
    if (!state.activeBook) {
      toast("请先在左侧选择或上传一本书", "err");
      return;
    }
    const input = $("chat-input");
    const question = (textOverride !== undefined ? textOverride : input.value).trim();
    if (!question) return;
    input.value = "";

    const history = state.messages.slice(-10).map((m) => ({ role: m.role, content: m.content }));
    const sessionId = await createSessionIfNeeded();

    state.messages.push({ role: "user", content: question });
    const assistantMsg = { role: "assistant", content: "", refs: [] };
    state.messages.push(assistantMsg);
    renderMessages();

    const lastBubble = $("chat-messages").lastElementChild.querySelector(".bubble");
    state.streaming = true;
    $("btn-send").disabled = true;

    try {
      const resp = await fetch(API + "/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          question,
          book: state.activeBook,
          mode: $("chat-mode").value,
          deep_search: $("chat-deep-search").checked,
          history,
          session_id: sessionId,
          user_id: state.userId,
        }),
      });
      if (!resp.ok) throw new Error((await resp.json()).detail || "请求失败");

      const reader = resp.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buf = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const lines = buf.split("\n");
        buf = lines.pop() || "";
        for (const line of lines) {
          if (!line.startsWith("data:")) continue;
          const raw = line.slice(5).trim();
          if (!raw) continue;
          try {
            const evt = JSON.parse(raw);
            if (evt.type === "queue") {
              lastBubble.innerHTML = `<span style="color:var(--ink-muted)">排队中，前方还有 ${evt.ahead} 个请求…</span>`;
            } else if (evt.type === "token") {
              assistantMsg.content += evt.content || "";
              lastBubble.innerHTML = renderMd(assistantMsg.content);
              $("chat-scroll").scrollTop = $("chat-scroll").scrollHeight;
            } else if (evt.type === "references") {
              assistantMsg.refs = evt.content || [];
            } else if (evt.type === "error") {
              assistantMsg.content = `请求异常：${evt.content}`;
              lastBubble.innerHTML = renderMd(assistantMsg.content);
            }
          } catch {}
        }
      }
      renderMessages();
      loadSessions();
    } catch (e) {
      assistantMsg.content = `答复失败：${e.message}`;
      renderMessages();
    } finally {
      state.streaming = false;
      $("btn-send").disabled = false;
    }
  }

  // ===== 知识图谱 =====
  function renderGraphData(data) {
    const container = $("graph-canvas");
    const nodes = (data.nodes || []).map((n) => ({
      id: n.id,
      label: n.label || n.id,
      title: n.description || n.id,
      _raw: n,
      color: {
        background: "#1B5263",
        border: "#123845",
        highlight: { background: "#B54634", border: "#8A3224" },
      },
      font: { color: "#FFFFFF", size: 13 },
    }));
    const edges = (data.edges || []).map((e) => ({
      from: e.from || e.source,
      to: e.to || e.target,
      label: e.label || e.relation || "",
      font: { size: 11, align: "middle", color: "#5B6770" },
      color: { color: "#B8B2A6", highlight: "#1B5263" },
      arrows: "to",
    }));
    $("graph-meta").textContent = `${nodes.length} 节点 · ${edges.length} 连线`;

    if (!window.vis) {
      container.innerHTML = `<div style="padding:32px;color:var(--ink-muted)">图谱渲染库未加载（需联网加载 vis-network）</div>`;
      return;
    }
    state.network = new window.vis.Network(
      container,
      { nodes: new window.vis.DataSet(nodes), edges: new window.vis.DataSet(edges) },
      {
        physics: { stabilization: { iterations: 120 }, barnesHut: { gravitationalConstant: -2600 } },
        interaction: { hover: true, tooltipDelay: 180 },
        nodes: { shape: "box", margin: 8, borderWidth: 1, shapeProperties: { borderRadius: 6 } },
      }
    );
    state.network.on("click", (params) => {
      if (!params.nodes.length) {
        $("graph-inspector").classList.remove("open");
        return;
      }
      const clicked = nodes.find((n) => n.id === params.nodes[0]);
      if (!clicked) return;
      state.selectedNode = clicked;
      $("insp-title").textContent = clicked.label;
      $("insp-desc").textContent = clicked._raw.description || "暂无实体描述";
      $("graph-inspector").classList.add("open");
    });
  }

  async function loadTopGraph() {
    if (!state.activeBook) {
      $("graph-meta").textContent = "请先在左侧选择一本书";
      return;
    }
    try {
      const r = await fetch(API + "/graph/top", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ book: state.activeBook, limit: 30 }),
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || "加载图谱失败");
      renderGraphData(d);
    } catch (e) {
      $("graph-meta").textContent = e.message;
    }
  }

  async function searchSubgraph(entityName) {
    if (!state.activeBook || !entityName) return;
    try {
      const r = await fetch(API + "/graph", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ book: state.activeBook, entity: entityName, depth: 2, limit: 50 }),
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || "未找到该实体");
      renderGraphData(d);
    } catch (e) {
      toast(e.message, "err");
    }
  }

  // ===== 极简下拉配置中心 =====
  async function loadSettingsData() {
    try {
      const [pRes, cRes] = await Promise.all([
        fetch(API + "/config/presets"),
        fetch(API + "/config"),
      ]);
      state.presets = await pRes.json();
      const cfg = await cRes.json();
      state.configValues = cfg.values || {};
      state.secretStatus = cfg.secret_status || {};

      populateAdvancedFields();
      populateDropdowns();
      renderSecretBadges();
    } catch (e) {
      toast("加载配置失败：" + e.message, "err");
    }
  }

  function populateAdvancedFields() {
    const v = state.configValues;
    const keys = [
      "llm_model", "llm_base_url", "llm_model_max_async",
      "query_llm_model", "query_llm_base_url", "query_llm_model_max_async",
      "embedding_model", "embedding_base_url", "embedding_dim",
      "rerank_model", "rerank_base_url", "enable_rerank",
      "docling_endpoint", "mineru_endpoint", "docling_process_options",
      "graph_storage", "vector_storage", "neo4j_uri", "neo4j_username", "qdrant_url",
      "top_k", "chunk_top_k", "hard_refuse_threshold", "max_upload_size_mb",
      "language", "response_type", "enable_bm25_supplement", "enable_query_rewrite", "include_references",
    ];
    for (const k of keys) setVal("f-" + k, v[k]);

    const opts = String(v.docling_process_options || "");
    $("ocr-opt-i").checked = opts.includes("i");
    $("ocr-opt-t").checked = opts.includes("t");
    $("ocr-opt-e").checked = opts.includes("e");
  }

  function syncOcrOptionsHidden() {
    const flags = ["R"];
    if ($("ocr-opt-i").checked) flags.push("i");
    if ($("ocr-opt-t").checked) flags.push("t");
    if ($("ocr-opt-e").checked) flags.push("e");
    setVal("f-docling_process_options", flags.join(""));
  }

  function fillSelect(selectId, list, currentMatcher, allowCustom = true) {
    const sel = $(selectId);
    sel.innerHTML = "";
    let matchedId = null;
    for (const item of list) {
      const opt = document.createElement("option");
      opt.value = item.id;
      opt.textContent = item.name;
      sel.appendChild(opt);
      if (!matchedId && currentMatcher(item)) matchedId = item.id;
    }
    if (allowCustom) {
      const customOpt = document.createElement("option");
      customOpt.value = "__custom__";
      customOpt.textContent = "自定义模型（在下方高级配置中填写）";
      sel.appendChild(customOpt);
    }
    sel.value = matchedId || (allowCustom ? "__custom__" : list[0]?.id || "");
  }

  function populateDropdowns() {
    const v = state.configValues;
    const p = state.presets;

    fillSelect("sel-extract_llm", p.extract_llm, (x) => x.model === v.llm_model && x.base_url === v.llm_base_url);
    fillSelect("sel-query_llm", p.query_llm, (x) => x.model === v.query_llm_model && x.base_url === v.query_llm_base_url);
    fillSelect("sel-embedding", p.embedding, (x) => x.model === v.embedding_model && x.base_url === v.embedding_base_url);
    fillSelect("sel-rerank", p.rerank, (x) => {
      const en = String(v.enable_rerank) === "true";
      if (!en) return x.enable === false;
      return x.enable !== false && x.model === v.rerank_model;
    });
    fillSelect("sel-ocr", p.ocr, (x) => x.engine === (v.pdf_parser_engine || "legacy"), false);

    // 存储架构映射
    const g = v.graph_storage || "MemgraphStorage";
    const vec = v.vector_storage || "NanoVectorDBStorage";
    if (g === "MemgraphStorage" && vec === "NanoVectorDBStorage") $("sel-storage_bundle").value = "lite";
    else if (g === "Neo4JStorage" && vec === "QdrantVectorDBStorage") $("sel-storage_bundle").value = "scale";
    else $("sel-storage_bundle").value = "custom";

    applyDropdownUi("extract_llm", false);
    applyDropdownUi("query_llm", false);
    applyDropdownUi("embedding", false);
    applyDropdownUi("rerank", false);
    applyDropdownUi("ocr", false);
    applyStorageBundleUi(false);
  }

  function applyDropdownUi(kind, writeToFields) {
    const selVal = $("sel-" + kind).value;
    const list = state.presets[kind] || [];
    const item = list.find((x) => x.id === selVal);
    const descEl = $("desc-" + kind);

    if (selVal === "__custom__") {
      if (descEl) descEl.textContent = "已选择自定义模式，请在下方「高级配置」中填写模型 ID 与 Base URL。";
      if (writeToFields) $("advanced-panel").open = true;
      toggleKeyVisibility(kind, true);
      return;
    }
    if (!item) return;
    if (descEl) descEl.textContent = item.desc || "";

    if (kind === "extract_llm") {
      if (writeToFields) {
        setVal("f-llm_model", item.model);
        setVal("f-llm_base_url", item.base_url);
        if (item.max_async) setVal("f-llm_model_max_async", item.max_async);
      }
      toggleKeyVisibility("extract_llm", item.requires_key !== false);
    } else if (kind === "query_llm") {
      if (writeToFields) {
        setVal("f-query_llm_model", item.model);
        setVal("f-query_llm_base_url", item.base_url);
        if (item.max_async) setVal("f-query_llm_model_max_async", item.max_async);
      }
      toggleKeyVisibility("query_llm", item.requires_key !== false);
    } else if (kind === "embedding") {
      if (writeToFields) {
        setVal("f-embedding_model", item.model);
        setVal("f-embedding_base_url", item.base_url);
        if (item.dim) setVal("f-embedding_dim", item.dim);
      }
      toggleKeyVisibility("embedding", item.requires_key !== false);
    } else if (kind === "rerank") {
      if (writeToFields) {
        setVal("f-enable_rerank", item.enable ? "true" : "false");
        setVal("f-rerank_model", item.model || "");
        setVal("f-rerank_base_url", item.base_url || "");
      }
      toggleKeyVisibility("rerank", Boolean(item.enable && item.requires_key !== false));
    } else if (kind === "ocr") {
      if (writeToFields && item.endpoint) {
        if (item.engine === "docling") setVal("f-docling_endpoint", item.endpoint);
        if (item.engine === "mineru") setVal("f-mineru_endpoint", item.endpoint);
      }
    }
  }

  function toggleKeyVisibility(kind, needsKey) {
    const wrap = $("keywrap-" + kind);
    const localBtn = $("localtest-" + kind);
    if (wrap) wrap.style.display = needsKey ? "flex" : "none";
    if (localBtn) localBtn.style.display = needsKey ? "none" : "flex";
  }

  function applyStorageBundleUi(writeToFields) {
    const mode = $("sel-storage_bundle").value;
    const desc = $("desc-storage_bundle");
    if (mode === "lite") {
      desc.textContent = "默认轻量组合：Memgraph 内存图库 + NanoVectorDB 本地落盘，仅需 2 个容器，内存占用最低。";
      if (writeToFields) {
        setVal("f-graph_storage", "MemgraphStorage");
        setVal("f-vector_storage", "NanoVectorDBStorage");
      }
    } else if (mode === "scale") {
      desc.textContent = "扩展集群组合：Neo4j 图库 + Qdrant 向量服务（需使用 docker compose --profile neo4j --profile qdrant 启动）。";
      if (writeToFields) {
        setVal("f-graph_storage", "Neo4JStorage");
        setVal("f-vector_storage", "QdrantVectorDBStorage");
      }
    } else {
      desc.textContent = "已在「高级配置」中分别指定图数据库与向量存储引擎。";
      if (writeToFields) $("advanced-panel").open = true;
    }
  }

  function renderSecretBadges() {
    for (const k of ["llm_api_key", "query_llm_api_key", "embedding_api_key", "rerank_api_key"]) {
      const badge = $("st-" + k);
      if (!badge) continue;
      const ok = Boolean(state.secretStatus[k]);
      badge.textContent = ok ? "已配置" : "未填写";
      badge.className = "status-pill " + (ok ? "ok" : "warn");
    }
  }

  async function runConnectionTest(target) {
    const msgId = (target === "graph" || target === "vector") ? "tm-storage" : "tm-" + target;
    const out = $(msgId);
    out.className = "test-msg";
    out.textContent = "正在检测连通性…";

    const payload = { target };
    if (target === "extract_llm") {
      payload.base_url = getVal("f-llm_base_url");
      payload.model = getVal("f-llm_model");
      payload.api_key = getVal("s-llm_api_key") || undefined;
    } else if (target === "query_llm") {
      payload.base_url = getVal("f-query_llm_base_url");
      payload.model = getVal("f-query_llm_model");
      payload.api_key = getVal("s-query_llm_api_key") || undefined;
    } else if (target === "embedding") {
      payload.base_url = getVal("f-embedding_base_url");
      payload.model = getVal("f-embedding_model");
      payload.api_key = getVal("s-embedding_api_key") || undefined;
    } else if (target === "rerank") {
      payload.base_url = getVal("f-rerank_base_url");
      payload.model = getVal("f-rerank_model");
      payload.api_key = getVal("s-rerank_api_key") || undefined;
    } else if (target === "ocr") {
      payload.engine = $("sel-ocr").value;
      payload.base_url = payload.engine === "mineru" ? getVal("f-mineru_endpoint") : getVal("f-docling_endpoint");
    } else if (target === "graph") {
      payload.engine = getVal("f-graph_storage");
      payload.uri = getVal("f-neo4j_uri");
      payload.username = getVal("f-neo4j_username");
      payload.password = getVal("s-neo4j_password") || undefined;
    } else if (target === "vector") {
      payload.engine = getVal("f-vector_storage");
      payload.uri = getVal("f-qdrant_url");
      payload.api_key = getVal("s-qdrant_api_key") || undefined;
    }

    try {
      const r = await fetch(API + "/config/test-connection", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const d = await r.json();
      out.className = "test-msg " + (d.ok ? "ok" : "err");
      out.textContent = (d.ok ? "连通正常" : "连接失败") + `（${d.latency_ms ?? 0}ms）：${d.detail || ""}`;
    } catch (e) {
      out.className = "test-msg err";
      out.textContent = "测试请求异常：" + e.message;
    }
  }

  async function saveAllConfig() {
    const btn = $("btn-save-config");
    btn.disabled = true;
    btn.textContent = "保存中…";
    syncOcrOptionsHidden();

    const updates = {
      llm_model: getVal("f-llm_model"),
      llm_base_url: getVal("f-llm_base_url"),
      llm_model_max_async: getVal("f-llm_model_max_async"),
      query_llm_model: getVal("f-query_llm_model"),
      query_llm_base_url: getVal("f-query_llm_base_url"),
      query_llm_model_max_async: getVal("f-query_llm_model_max_async"),
      embedding_model: getVal("f-embedding_model"),
      embedding_base_url: getVal("f-embedding_base_url"),
      embedding_dim: getVal("f-embedding_dim"),
      enable_rerank: getVal("f-enable_rerank"),
      rerank_model: getVal("f-rerank_model"),
      rerank_base_url: getVal("f-rerank_base_url"),
      pdf_parser_engine: $("sel-ocr").value,
      docling_endpoint: getVal("f-docling_endpoint"),
      mineru_endpoint: getVal("f-mineru_endpoint"),
      docling_process_options: getVal("f-docling_process_options"),
      graph_storage: getVal("f-graph_storage"),
      vector_storage: getVal("f-vector_storage"),
      neo4j_uri: getVal("f-neo4j_uri"),
      neo4j_username: getVal("f-neo4j_username"),
      qdrant_url: getVal("f-qdrant_url"),
      top_k: getVal("f-top_k"),
      chunk_top_k: getVal("f-chunk_top_k"),
      hard_refuse_threshold: getVal("f-hard_refuse_threshold"),
      max_upload_size_mb: getVal("f-max_upload_size_mb"),
      language: getVal("f-language"),
      response_type: getVal("f-response_type"),
      enable_bm25_supplement: getVal("f-enable_bm25_supplement"),
      enable_query_rewrite: getVal("f-enable_query_rewrite"),
      include_references: getVal("f-include_references"),
    };

    const secrets = {};
    for (const sk of [
      "llm_api_key", "query_llm_api_key", "embedding_api_key",
      "rerank_api_key", "qdrant_api_key", "neo4j_password",
    ]) {
      const val = getVal("s-" + sk);
      if (val) secrets[sk] = val;
    }

    try {
      const r1 = await fetch(API + "/config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(updates),
      });
      if (!r1.ok) throw new Error((await r1.json()).detail || "保存配置失败");
      const d1 = await r1.json();

      let secCount = 0;
      if (Object.keys(secrets).length) {
        const r2 = await fetch(API + "/config/secrets", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(secrets),
        });
        if (!r2.ok) throw new Error((await r2.json()).detail || "保存密钥失败");
        secCount = (await r2.json()).saved.length;
        for (const sk of Object.keys(secrets)) setVal("s-" + sk, "");
      }

      toast(`已保存 ${d1.saved.length} 项配置` + (secCount ? `与 ${secCount} 项密钥` : "") + "，重启后端后生效", "ok");
      await loadSettingsData();
    } catch (e) {
      toast("保存失败：" + e.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "保存配置";
    }
  }

  // ===== 事件绑定与初始化 =====
  function bindEvents() {
    document.querySelectorAll(".view-tab, #btn-open-settings").forEach((el) => {
      el.onclick = () => switchView(el.dataset.view);
    });
    $("btn-menu").onclick = () => $("sidebar").classList.toggle("open");
    $("btn-refresh-books").onclick = loadBooks;
    $("btn-new-session").onclick = () => {
      state.activeSessionId = null;
      state.messages = [];
      renderSessions();
      renderMessages();
      switchView("chat");
    };

    $("btn-send").onclick = () => sendChat();
    $("chat-input").onkeydown = (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        sendChat();
      }
    };
    document.querySelectorAll(".prompt-chip").forEach((chip) => {
      chip.onclick = () => sendChat(chip.dataset.prompt);
    });

    // 图谱事件
    $("btn-graph-top").onclick = loadTopGraph;
    $("btn-graph-search").onclick = () => searchSubgraph($("graph-search").value.trim());
    $("graph-search").onkeydown = (e) => {
      if (e.key === "Enter") searchSubgraph($("graph-search").value.trim());
    };
    $("btn-insp-expand").onclick = () => {
      if (state.selectedNode) searchSubgraph(state.selectedNode.label);
    };
    $("btn-insp-ask").onclick = () => {
      if (!state.selectedNode) return;
      const name = state.selectedNode.label;
      switchView("chat");
      sendChat(`请结合原书内容，详细介绍“${name}”及其在书中的关键作用与关联人物。`);
    };
    $("btn-cypher-run").onclick = async () => {
      const cypher = $("cypher-input").value.trim();
      const out = $("cypher-out");
      out.style.display = "block";
      out.textContent = "执行中…";
      try {
        const r = await fetch(API + "/cypher", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ cypher, limit: 50 }),
        });
        const d = await r.json();
        out.textContent = r.ok ? JSON.stringify(d.rows, null, 2) : `错误：${d.detail}`;
      } catch (e) {
        out.textContent = `错误：${e.message}`;
      }
    };

    // 配置中心下拉联动
    for (const kind of ["extract_llm", "query_llm", "embedding", "rerank", "ocr"]) {
      $("sel-" + kind).onchange = () => applyDropdownUi(kind, true);
    }
    $("sel-storage_bundle").onchange = () => applyStorageBundleUi(true);
    for (const id of ["ocr-opt-i", "ocr-opt-t", "ocr-opt-e"]) {
      $(id).onchange = syncOcrOptionsHidden;
    }
    document.querySelectorAll("[data-test]").forEach((btn) => {
      btn.onclick = () => runConnectionTest(btn.dataset.test);
    });
    $("btn-save-config").onclick = saveAllConfig;
  }

  initTheme();
  initUpload();
  bindEvents();
  loadBooks();
  loadSettingsData();

  if (window.location.pathname === "/settings" || window.location.hash === "#settings") {
    switchView("settings", false);
  }
})();
