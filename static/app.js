/* 青墨书斋 (QingMo-BookRAG) · 前端主控逻辑 */
(() => {
  const $ = (id) => document.getElementById(id);
  const API = "";

  // 缓存初始欢迎节点，避免清空消息区后丢失引用
  const welcomeEl = $("chat-welcome");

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
    abortController: null,
    presets: null,
    configValues: {},
    secretStatus: {},
    authEnabled: false,
    needsRestart: false,
    network: null,
    lastGraphData: null,
    selectedNode: null,
  };

  // ===== 工具函数 =====
  function sessionIdOf(s) {
    return s ? (s.id || s.session_id || null) : null;
  }

  function getAdminToken() {
    try {
      return (sessionStorage.getItem("bookqa_admin_token") || "").trim();
    } catch {
      return "";
    }
  }

  function setAdminToken(token) {
    const val = String(token || "").trim();
    try {
      if (val) sessionStorage.setItem("bookqa_admin_token", val);
      else sessionStorage.removeItem("bookqa_admin_token");
    } catch {}
  }

  function adminHeaders(extra = {}) {
    const headers = { ...extra };
    const token = getAdminToken();
    if (token) headers["X-Admin-Token"] = token;
    return headers;
  }

  function handleAdminUnauthorized(res) {
    if (res && res.status === 401) {
      toast("需要管理员访问令牌 (401)：请在「配置中心」顶部填写 X-Admin-Token", "err");
      return true;
    }
    return false;
  }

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
    const raw = text || "";
    if (
      window.marked &&
      typeof window.marked.parse === "function" &&
      window.DOMPurify &&
      typeof window.DOMPurify.sanitize === "function"
    ) {
      const html = window.marked.parse(raw);
      return window.DOMPurify.sanitize(html, { USE_PROFILES: { html: true } });
    }
    return escapeHtml(raw).replace(/\n/g, "<br>");
  }

  function formatMs(ms) {
    const n = Number(ms);
    if (!Number.isFinite(n) || n < 0) return "";
    return n >= 1000 ? `${(n / 1000).toFixed(2)}s` : `${Math.round(n)}ms`;
  }

  function formatMetaLine(meta) {
    if (!meta || typeof meta !== "object") return "";
    const parts = [];
    if (meta.refused) parts.push("拒答护栏已触发");
    if (meta.aborted) parts.push("已手动停止");

    const lrMs = Number(meta.lightrag_ms || 0);
    const bmMs = Number(meta.bm25_ms || 0);
    if (lrMs > 0 && bmMs > 0) {
      parts.push(`检索 ${formatMs(lrMs + bmMs)}`);
    } else if (lrMs > 0) {
      parts.push(`检索 ${formatMs(lrMs)}`);
    } else if (bmMs > 0) {
      parts.push(`BM25 ${formatMs(bmMs)}`);
    }

    if (meta.ttft_ms !== undefined && meta.ttft_ms !== null) {
      parts.push(`首字 ${formatMs(meta.ttft_ms)}`);
    }
    if (meta.total_ms !== undefined && meta.total_ms !== null) {
      parts.push(`总计 ${formatMs(meta.total_ms)}`);
    }
    if (meta.hit_chunks !== undefined && meta.hit_chunks !== null) {
      parts.push(`命中 ${meta.hit_chunks} 段`);
    }
    if (meta.bm25_hits !== undefined && meta.bm25_hits !== null && Number(meta.bm25_hits) > 0) {
      parts.push(`BM25 +${meta.bm25_hits}`);
    }
    return parts.join(" · ");
  }

  function buildRefCardHtml(r) {
    if (typeof r === "string") {
      return `<div class="ref-card"><div class="ref-head"><span class="ref-pill graph">图谱</span><span class="ref-loc">${escapeHtml(r)}</span></div></div>`;
    }
    if (!r || typeof r !== "object") return "";

    const idxHtml = r.index !== undefined && r.index !== null
      ? `<span class="ref-idx">[${escapeHtml(r.index)}]</span>`
      : "";

    const srcLower = String(r.source || "").toLowerCase();
    let pillClass = "graph";
    let pillText = "图谱";
    if (srcLower.includes("bm25")) {
      if (Number(r.hop) >= 2) {
        pillClass = "bm25-hop2";
        pillText = "BM25·二跳";
      } else {
        pillClass = "bm25";
        pillText = "BM25";
      }
    } else if (srcLower && !["graph", "lightrag", "kg"].includes(srcLower)) {
      pillClass = "other";
      pillText = r.source;
    }
    const pillHtml = `<span class="ref-pill ${pillClass}">${escapeHtml(pillText)}</span>`;

    const locParts = [];
    if (r.chapter) locParts.push(String(r.chapter));
    if (r.page !== undefined && r.page !== null && String(r.page).trim() !== "") {
      locParts.push(`第 ${r.page} 页`);
    }
    const locText = locParts.length
      ? locParts.join(" · ")
      : (r.file_path || r.reference_id || "未知出处");
    const locTitle = r.file_path ? ` title="${escapeHtml(r.file_path)}"` : "";
    const locHtml = `<span class="ref-loc"${locTitle}>${escapeHtml(locText)}</span>`;

    const hasScore = r.score !== undefined && r.score !== null && !Number.isNaN(Number(r.score));
    const scoreHtml = hasScore
      ? `<span class="ref-score">score ${Number(r.score).toFixed(2)}</span>`
      : "";

    const snippetHtml = r.snippet
      ? `<div class="ref-snippet">“${escapeHtml(r.snippet)}”</div>`
      : "";

    return `<div class="ref-card"><div class="ref-head">${idxHtml}${pillHtml}${locHtml}${scoreHtml}</div>${snippetHtml}</div>`;
  }

  function buildInkTypingHtml(label = "正在检索书库并斟酌作答…") {
    return `<div class="ink-typing"><span class="ink-dots" aria-hidden="true"><span></span><span></span><span></span></span><span>${escapeHtml(label)}</span></div>`;
  }

  async function copyText(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(text);
      return;
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    document.body.removeChild(ta);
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

  function autoResizeInput() {
    const input = $("chat-input");
    if (!input) return;
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 180) + "px";
  }

  function setDrawerOpen(open) {
    const sb = $("sidebar");
    const bd = $("sidebar-backdrop");
    if (sb) sb.classList.toggle("open", open);
    if (bd) bd.classList.toggle("show", open);
  }

  // ===== 主题切换 =====
  function updateThemeIcon(theme) {
    const icon = $("theme-icon");
    if (!icon) return;
    if (theme === "dark") {
      // 当前夜间：显示太阳图标以切回宣纸日间
      icon.innerHTML = `<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32 1.41 1.41M2 12h2m16 0h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>`;
    } else {
      // 当前日间：显示弯月图标以切换墨夜主题
      icon.innerHTML = `<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>`;
    }
  }

  function initTheme() {
    const saved = localStorage.getItem("bookqa_theme") || "light";
    document.documentElement.setAttribute("data-theme", saved);
    updateThemeIcon(saved);
    $("btn-theme").onclick = () => {
      const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      localStorage.setItem("bookqa_theme", next);
      updateThemeIcon(next);
      if (state.lastGraphData && state.network) {
        renderGraphData(state.lastGraphData);
      }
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
    setDrawerOpen(false);

    if (pushUrl && window.history && window.history.replaceState) {
      const url = view === "settings" ? "/settings" : "/";
      if (window.location.pathname !== url) {
        window.history.replaceState({}, "", url);
      }
    }

    if (view === "graph") {
      updateCypherStorageNotice();
      if (state.activeBook) loadTopGraph();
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
    } catch {
      $("book-list").innerHTML = `<li class="side-empty">加载书库失败</li>`;
    }
  }

  function bookNameOf(item) {
    return item.book || item.workspace || item.file_name || item.name || String(item);
  }

  function renderBooks() {
    const ul = $("book-list");
    if (!state.books.length) {
      ul.innerHTML = `<li class="side-empty">暂无藏书，拖入上方区域收录</li>`;
      return;
    }
    ul.innerHTML = "";
    for (const item of state.books) {
      const name = bookNameOf(item);
      const li = document.createElement("li");
      li.className = "side-item" + (state.activeBook === name ? " active" : "");
      li.innerHTML = `
        <span class="side-item-name" title="${escapeHtml(name)}">${escapeHtml(name)}</span>
        <button class="side-item-del" title="删除此书" type="button">删除</button>
      `;
      li.onclick = (e) => {
        if (e.target.closest(".side-item-del")) return;
        selectBook(name);
        setDrawerOpen(false);
      };
      li.querySelector(".side-item-del").onclick = async (e) => {
        e.stopPropagation();
        if (!confirm(`确定删除《${name}》及其知识图谱和索引吗？`)) return;
        const r = await fetch(API + "/documents/" + encodeURIComponent(name), {
          method: "DELETE",
          headers: adminHeaders(),
        });
        if (handleAdminUnauthorized(r)) return;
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
      const totalNodes = d.total_nodes ?? d.entities ?? 0;
      const totalRels = d.total_relationships ?? d.relations ?? 0;
      $("active-book-stat").textContent = `${totalNodes} 实体 · ${totalRels} 关系`;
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
      const r = await fetch(API + "/documents/upload", {
        method: "POST",
        headers: adminHeaders(),
        body: fd,
      });
      if (handleAdminUnauthorized(r)) {
        banner.className = "task-banner err";
        banner.textContent = "上传需要管理员访问令牌，请在「配置中心」顶部填写 X-Admin-Token";
        return;
      }
      const d = await r.json().catch(() => ({}));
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
      const sid = sessionIdOf(s);
      const li = document.createElement("li");
      li.className = "side-item" + (state.activeSessionId === sid ? " active" : "");
      const title = s.title || "未命名对话";
      li.innerHTML = `
        <span class="side-item-name" title="${escapeHtml(title)}">${escapeHtml(title)}</span>
        <button class="side-item-del" title="删除对话" type="button">删除</button>
      `;
      li.onclick = (e) => {
        if (e.target.closest(".side-item-del")) return;
        openSession(sid);
      };
      li.querySelector(".side-item-del").onclick = async (e) => {
        e.stopPropagation();
        await fetch(
          `${API}/sessions/${encodeURIComponent(sid)}?user_id=${encodeURIComponent(state.userId)}`,
          { method: "DELETE" }
        );
        if (state.activeSessionId === sid) {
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
    if (!sessionId) return;
    const r = await fetch(
      `${API}/sessions/${encodeURIComponent(sessionId)}?user_id=${encodeURIComponent(state.userId)}`
    );
    if (!r.ok) return;
    const s = await r.json();
    state.activeSessionId = sessionIdOf(s) || sessionId;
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
    const sid = sessionIdOf(s);
    state.activeSessionId = sid;
    await loadSessions();
    return sid;
  }

  function renderMessages() {
    const box = $("chat-messages");
    if (!state.messages.length) {
      box.innerHTML = "";
      if (welcomeEl) {
        welcomeEl.style.display = "block";
        box.appendChild(welcomeEl);
      }
      return;
    }
    if (welcomeEl) welcomeEl.style.display = "none";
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
      wrap.appendChild(bubble);
      return wrap;
    }

    if (m.pending && !m.content) {
      bubble.innerHTML = buildInkTypingHtml();
    } else {
      bubble.innerHTML = renderMd(m.content || "…");
    }

    if (m.refs && m.refs.length) {
      const det = document.createElement("details");
      det.className = "refs-box";
      det.innerHTML = `<summary>原文与图谱引用（${m.refs.length} 条）</summary><div class="refs-list">${m.refs
        .map((r) => buildRefCardHtml(r))
        .join("")}</div>`;
      bubble.appendChild(det);
    }
    wrap.appendChild(bubble);

    const metaText = m.meta ? formatMetaLine(m.meta) : "";
    const canCopy = Boolean(m.content && !m.pending);
    if (metaText || canCopy) {
      const footer = document.createElement("div");
      footer.className = "msg-footer";

      if (metaText) {
        const metaEl = document.createElement("div");
        metaEl.className = "msg-meta" + (m.meta && m.meta.refused ? " refused" : "");
        metaEl.textContent = metaText;
        footer.appendChild(metaEl);
      }

      if (canCopy) {
        const copyBtn = document.createElement("button");
        copyBtn.type = "button";
        copyBtn.className = "msg-copy-btn";
        copyBtn.title = "复制此条回答（Markdown）";
        copyBtn.innerHTML = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg><span>复制</span>`;
        copyBtn.onclick = async () => {
          try {
            await copyText(m.content);
            copyBtn.classList.add("copied");
            copyBtn.querySelector("span").textContent = "已复制";
            setTimeout(() => {
              copyBtn.classList.remove("copied");
              const sp = copyBtn.querySelector("span");
              if (sp) sp.textContent = "复制";
            }, 1800);
          } catch {
            toast("复制失败，请手动选中复制", "err");
          }
        };
        footer.appendChild(copyBtn);
      }

      wrap.appendChild(footer);
    }

    return wrap;
  }

  function setStreamingUi(active) {
    state.streaming = active;
    const sendBtn = $("btn-send");
    const stopBtn = $("btn-stop");
    if (sendBtn) {
      sendBtn.disabled = active;
      sendBtn.style.display = active ? "none" : "inline-flex";
    }
    if (stopBtn) {
      stopBtn.style.display = active ? "inline-flex" : "none";
    }
  }

  function stopStreaming() {
    if (state.abortController) {
      state.abortController.abort();
      state.abortController = null;
    }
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
    autoResizeInput();

    const history = state.messages.slice(-10).map((m) => ({ role: m.role, content: m.content }));
    const sessionId = await createSessionIfNeeded();

    state.messages.push({ role: "user", content: question });
    const assistantMsg = { role: "assistant", content: "", refs: [], meta: null, pending: true };
    state.messages.push(assistantMsg);
    renderMessages();

    const lastBubble = $("chat-messages").lastElementChild.querySelector(".bubble");
    const controller = new AbortController();
    state.abortController = controller;
    setStreamingUi(true);

    try {
      const resp = await fetch(API + "/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: controller.signal,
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
      if (!resp.ok) {
        const errData = await resp.json().catch(() => ({}));
        throw new Error(errData.detail || "请求失败");
      }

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
              const ahead = evt.ahead ?? 0;
              lastBubble.innerHTML = buildInkTypingHtml(`排队中，前方还有 ${ahead} 个请求…`);
            } else if (evt.type === "token") {
              assistantMsg.pending = false;
              assistantMsg.content += evt.content || "";
              lastBubble.innerHTML = renderMd(assistantMsg.content);
              $("chat-scroll").scrollTop = $("chat-scroll").scrollHeight;
            } else if (evt.type === "refuse") {
              assistantMsg.pending = false;
              assistantMsg.content = evt.content || "知识库中未找到足够信息回答此问题。";
              lastBubble.innerHTML = renderMd(assistantMsg.content);
              $("chat-scroll").scrollTop = $("chat-scroll").scrollHeight;
            } else if (evt.type === "references") {
              assistantMsg.refs = Array.isArray(evt.content) ? evt.content : [];
            } else if (evt.type === "meta") {
              assistantMsg.meta = evt.content || evt.meta || null;
            } else if (evt.type === "done") {
              if (evt.meta) assistantMsg.meta = evt.meta;
            } else if (evt.type === "error") {
              assistantMsg.pending = false;
              assistantMsg.content = `请求异常：${evt.content || "未知错误"}`;
              lastBubble.innerHTML = renderMd(assistantMsg.content);
            }
          } catch {}
        }
      }
      assistantMsg.pending = false;
      renderMessages();
      loadSessions();
    } catch (e) {
      assistantMsg.pending = false;
      if (e && e.name === "AbortError") {
        if (!assistantMsg.content) {
          assistantMsg.content = "已停止本次生成。";
        }
        assistantMsg.meta = { ...(assistantMsg.meta || {}), aborted: true };
        toast("已停止生成");
      } else {
        assistantMsg.content = `答复失败：${e.message}`;
      }
      renderMessages();
    } finally {
      state.abortController = null;
      setStreamingUi(false);
    }
  }

  // ===== 知识图谱 =====
  function getGraphThemePalette() {
    const dark = document.documentElement.getAttribute("data-theme") === "dark";
    if (dark) {
      return {
        nodeBg: "#1F4858",
        nodeBorder: "#5FB3C9",
        nodeHoverBg: "#275A6E",
        nodeHoverBorder: "#87CFE2",
        nodeHighlightBg: "#B95443",
        nodeHighlightBorder: "#E88D7D",
        nodeFont: "#ECF4F7",
        edgeColor: "#3A4B5A",
        edgeHover: "#5FB3C9",
        edgeHighlight: "#5FB3C9",
        edgeFont: "#9AA8B5",
        edgeFontStroke: "#0F1419",
      };
    }
    return {
      nodeBg: "#164E5E",
      nodeBorder: "#0E3845",
      nodeHoverBg: "#1D6174",
      nodeHoverBorder: "#0E3845",
      nodeHighlightBg: "#B54634",
      nodeHighlightBorder: "#8B3224",
      nodeFont: "#FFFFFF",
      edgeColor: "#C5BEB0",
      edgeHover: "#164E5E",
      edgeHighlight: "#164E5E",
      edgeFont: "#52606B",
      edgeFontStroke: "#F7F5EE",
    };
  }

  function updateCypherStorageNotice() {
    const note = $("cypher-nx-note");
    if (!note) return;
    const engine = state.configValues.graph_storage || getVal("f-graph_storage") || "NetworkXStorage";
    note.style.display = engine === "NetworkXStorage" ? "block" : "none";
  }

  function renderGraphData(data) {
    state.lastGraphData = data;
    const container = $("graph-canvas");
    const pal = getGraphThemePalette();

    const rawEdges = data.edges || [];
    const degreeMap = new Map();
    for (const e of rawEdges) {
      const src = e.from || e.source;
      const tgt = e.to || e.target;
      if (src) degreeMap.set(src, (degreeMap.get(src) || 0) + 1);
      if (tgt) degreeMap.set(tgt, (degreeMap.get(tgt) || 0) + 1);
    }

    const nodes = (data.nodes || []).map((n) => {
      const displayName = n.name || n.id;
      const typeTag = n.label ? ` [${n.label}]` : "";
      const tip = `${displayName}${typeTag}${n.description ? "\n" + n.description : ""}`;
      const degree = n.degree !== undefined && n.degree !== null
        ? Number(n.degree)
        : (degreeMap.get(n.id) || 0);
      return {
        id: n.id,
        label: displayName,
        title: tip,
        _raw: n,
        _degree: degree,
        color: {
          background: pal.nodeBg,
          border: pal.nodeBorder,
          hover: { background: pal.nodeHoverBg, border: pal.nodeHoverBorder },
          highlight: { background: pal.nodeHighlightBg, border: pal.nodeHighlightBorder },
        },
        font: { color: pal.nodeFont, size: 13, face: "Noto Sans SC, Inter, sans-serif" },
      };
    });

    const edges = rawEdges.map((e) => ({
      from: e.from || e.source,
      to: e.to || e.target,
      label: e.type || e.label || e.relation || "",
      title: e.description || e.type || e.label || e.relation || "",
      font: {
        size: 11,
        align: "middle",
        color: pal.edgeFont,
        strokeWidth: 3,
        strokeColor: pal.edgeFontStroke,
      },
      color: { color: pal.edgeColor, hover: pal.edgeHover, highlight: pal.edgeHighlight },
      smooth: { type: "continuous" },
      arrows: { to: { enabled: true, scaleFactor: 0.72 } },
    }));

    $("graph-meta").textContent = `${nodes.length} 节点 · ${edges.length} 连线`;

    if (!window.vis) {
      container.innerHTML = `<div style="padding:32px;color:var(--ink-muted)">图谱渲染库未加载（需联网加载 vis-network）</div>`;
      return;
    }

    if (state.network && typeof state.network.destroy === "function") {
      state.network.destroy();
    }

    state.network = new window.vis.Network(
      container,
      { nodes: new window.vis.DataSet(nodes), edges: new window.vis.DataSet(edges) },
      {
        physics: {
          stabilization: { iterations: 120 },
          barnesHut: { gravitationalConstant: -2600, springLength: 130 },
        },
        interaction: { hover: true, tooltipDelay: 180, navigationButtons: false },
        nodes: {
          shape: "box",
          margin: { top: 7, right: 11, bottom: 7, left: 11 },
          borderWidth: 1.4,
          shapeProperties: { borderRadius: 7 },
          shadow: { enabled: true, color: "rgba(0,0,0,0.08)", size: 6, x: 0, y: 2 },
        },
        edges: { width: 1.25, selectionWidth: 2 },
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
      $("insp-title").textContent = clicked._raw.name || clicked.id;

      const typeEl = $("insp-type");
      if (typeEl) {
        const entityType = clicked._raw.label || "";
        typeEl.textContent = entityType;
        typeEl.style.display = entityType ? "inline-flex" : "none";
      }

      const degEl = $("insp-degree");
      if (degEl) {
        const deg = clicked._degree ?? 0;
        degEl.textContent = `关联度 ${deg}`;
        degEl.style.display = "inline-flex";
      }

      $("insp-desc").textContent = clicked._raw.description || "暂无实体描述";
      $("graph-inspector").classList.add("open");
    });
  }

  function zoomGraph(factor) {
    if (!state.network) return;
    const scale = state.network.getScale();
    const next = Math.max(0.18, Math.min(3.5, scale * factor));
    state.network.moveTo({
      scale: next,
      animation: { duration: 200, easingFunction: "easeInOutQuad" },
    });
  }

  function fitGraph() {
    if (!state.network) return;
    state.network.fit({ animation: { duration: 260, easingFunction: "easeInOutQuad" } });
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
      state.authEnabled = Boolean(cfg.auth_enabled);
      state.needsRestart = Boolean(cfg.needs_restart);

      populateAdvancedFields();
      populateDropdowns();
      renderSecretBadges();
      renderAuthStatus();
      updateCypherStorageNotice();
    } catch (e) {
      toast("加载配置失败：" + e.message, "err");
    }
  }

  function renderAuthStatus() {
    const authPill = $("st-auth-mode");
    if (authPill) {
      authPill.textContent = state.authEnabled ? "已开启鉴权" : "本地免鉴权";
      authPill.className = "status-pill " + (state.authEnabled ? "ok" : "muted");
    }
    setVal("admin-session-token", getAdminToken());
    const saveNote = $("save-note");
    if (saveNote) {
      saveNote.textContent = state.needsRestart
        ? "当前存在仅启动期生效的底层参数变动，建议重启后端以完全生效"
        : "配置写入 config.yaml，密钥仅写入本机 .env，绝大多数改动保存后立即热生效（无需重启）";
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
      "max_context_chars", "allow_private_test_urls",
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

  function resolveStorageBundle(graphEngine, vectorEngine) {
    if (graphEngine === "NetworkXStorage" && vectorEngine === "NanoVectorDBStorage") return "zero";
    if (graphEngine === "MemgraphStorage" && vectorEngine === "NanoVectorDBStorage") return "lite";
    if (graphEngine === "Neo4JStorage" && vectorEngine === "QdrantVectorDBStorage") return "scale";
    return "custom";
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

    // 存储架构映射（默认零容器 NetworkXStorage + NanoVectorDBStorage）
    const g = v.graph_storage || "NetworkXStorage";
    const vec = v.vector_storage || "NanoVectorDBStorage";
    $("sel-storage_bundle").value = resolveStorageBundle(g, vec);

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
    if (mode === "zero") {
      desc.textContent = "极简零容器组合：本地 NetworkX GraphML 图谱 + NanoVectorDB 向量落盘，无需 Docker 或任何外部数据库，开箱即用。";
      if (writeToFields) {
        setVal("f-graph_storage", "NetworkXStorage");
        setVal("f-vector_storage", "NanoVectorDBStorage");
      }
    } else if (mode === "lite") {
      desc.textContent = "轻量图库组合：Memgraph 内存图库 + NanoVectorDB 本地落盘，支持只读 Cypher 查询（需 docker compose --profile memgraph 启动）。";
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
    updateCypherStorageNotice();
  }

  function renderSecretBadges() {
    for (const k of ["llm_api_key", "query_llm_api_key", "embedding_api_key", "rerank_api_key", "admin_api_token"]) {
      const badge = $("st-" + k);
      if (!badge) continue;
      const ok = Boolean(state.secretStatus[k]);
      badge.textContent = ok ? "已配置" : (k === "admin_api_token" ? "未设置" : "未填写");
      badge.className = "status-pill " + (ok ? "ok" : "warn") + (k === "admin_api_token" ? " inline-pill" : "");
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
      payload.base_url = getVal("f-qdrant_url");
      payload.api_key = getVal("s-qdrant_api_key") || undefined;
    }

    try {
      const r = await fetch(API + "/config/test-connection", {
        method: "POST",
        headers: adminHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify(payload),
      });
      if (handleAdminUnauthorized(r)) {
        out.className = "test-msg err";
        out.textContent = "鉴权失败 (401)：请在上方填写管理员访问令牌 (X-Admin-Token)";
        return;
      }
      const d = await r.json().catch(() => ({}));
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
      max_context_chars: getVal("f-max_context_chars"),
      allow_private_test_urls: getVal("f-allow_private_test_urls"),
    };

    const secrets = {};
    for (const sk of [
      "llm_api_key", "query_llm_api_key", "embedding_api_key",
      "rerank_api_key", "qdrant_api_key", "neo4j_password", "admin_api_token",
    ]) {
      const val = getVal("s-" + sk);
      if (val) secrets[sk] = val;
    }

    try {
      const r1 = await fetch(API + "/config", {
        method: "PUT",
        headers: adminHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify(updates),
      });
      if (handleAdminUnauthorized(r1)) return;
      const d1 = await r1.json().catch(() => ({}));
      if (!r1.ok) throw new Error(d1.detail || "保存配置失败");

      let secCount = 0;
      let d2 = null;
      if (Object.keys(secrets).length) {
        const r2 = await fetch(API + "/config/secrets", {
          method: "PUT",
          headers: adminHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify(secrets),
        });
        if (handleAdminUnauthorized(r2)) return;
        d2 = await r2.json().catch(() => ({}));
        if (!r2.ok) throw new Error(d2.detail || "保存密钥失败");
        secCount = (d2.saved || []).length;
        if (secrets.admin_api_token && (d2.saved || []).includes("admin_api_token")) {
          setAdminToken(secrets.admin_api_token);
        }
        for (const sk of Object.keys(secrets)) setVal("s-" + sk, "");
      }

      const needsRestart = Boolean(d1.needs_restart || (d2 && d2.needs_restart));
      const summary = `${(d1.saved || []).length} 项配置` + (secCount ? `与 ${secCount} 项密钥` : "");
      if (needsRestart) {
        toast(`已保存 ${summary}，部分底层参数需重启后端后生效`, "ok");
      } else {
        toast(`已保存并热生效（无需重启）：${summary}`, "ok");
      }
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
    $("btn-menu").onclick = () => setDrawerOpen(!$("sidebar").classList.contains("open"));
    if ($("sidebar-backdrop")) {
      $("sidebar-backdrop").onclick = () => setDrawerOpen(false);
    }
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        setDrawerOpen(false);
        const insp = $("graph-inspector");
        if (insp) insp.classList.remove("open");
      }
    });

    $("btn-refresh-books").onclick = loadBooks;
    $("btn-new-session").onclick = () => {
      stopStreaming();
      state.activeSessionId = null;
      state.messages = [];
      renderSessions();
      renderMessages();
      switchView("chat");
    };

    $("btn-send").onclick = () => sendChat();
    if ($("btn-stop")) {
      $("btn-stop").onclick = stopStreaming;
    }
    $("chat-input").oninput = autoResizeInput;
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
    if ($("btn-graph-zoom-in")) $("btn-graph-zoom-in").onclick = () => zoomGraph(1.25);
    if ($("btn-graph-zoom-out")) $("btn-graph-zoom-out").onclick = () => zoomGraph(0.8);
    if ($("btn-graph-fit")) $("btn-graph-fit").onclick = fitGraph;
    if ($("btn-insp-close")) {
      $("btn-insp-close").onclick = () => $("graph-inspector").classList.remove("open");
    }
    $("btn-insp-expand").onclick = () => {
      if (state.selectedNode) searchSubgraph(state.selectedNode.id);
    };
    $("btn-insp-ask").onclick = () => {
      if (!state.selectedNode) return;
      const name = state.selectedNode.id;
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
          headers: adminHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify({ cypher, limit: 50 }),
        });
        if (handleAdminUnauthorized(r)) {
          out.textContent = "错误：鉴权失败 (401)，请在「配置中心」顶部填写管理员访问令牌 (X-Admin-Token)";
          return;
        }
        const d = await r.json().catch(() => ({}));
        out.textContent = r.ok ? JSON.stringify(d.rows, null, 2) : `错误：${d.detail || "执行失败"}`;
      } catch (e) {
        out.textContent = `错误：${e.message}`;
      }
    };

    // 管理员令牌会话控制
    const applyAdminToken = () => {
      const val = getVal("admin-session-token");
      setAdminToken(val);
      toast(val ? "管理员令牌已应用于当前会话" : "已清空当前会话管理员令牌", "ok");
    };
    if ($("btn-apply-admin-token")) {
      $("btn-apply-admin-token").onclick = applyAdminToken;
    }
    if ($("btn-clear-admin-token")) {
      $("btn-clear-admin-token").onclick = () => {
        setVal("admin-session-token", "");
        setAdminToken("");
        toast("已清除当前会话的管理员令牌");
      };
    }
    if ($("admin-session-token")) {
      $("admin-session-token").onkeydown = (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          applyAdminToken();
        }
      };
    }

    // 配置中心下拉联动
    for (const kind of ["extract_llm", "query_llm", "embedding", "rerank", "ocr"]) {
      $("sel-" + kind).onchange = () => applyDropdownUi(kind, true);
    }
    $("sel-storage_bundle").onchange = () => applyStorageBundleUi(true);
    const syncBundleFromEngines = () => {
      $("sel-storage_bundle").value = resolveStorageBundle(
        getVal("f-graph_storage"),
        getVal("f-vector_storage")
      );
      applyStorageBundleUi(false);
    };
    if ($("f-graph_storage")) $("f-graph_storage").onchange = syncBundleFromEngines;
    if ($("f-vector_storage")) $("f-vector_storage").onchange = syncBundleFromEngines;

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
