"""v1.1 RAG 核心、池化/数据库、可观测性、前端契约与 CLI 综合测试。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

import config
import main as cli_main
from config import settings
from src import api, bm25_index, db, loader, observability, query, remote_models
from src.rag_pool import RagPool


# ---------- 1. RagPool 异常回滚与 invalidate_all() ----------


async def test_rag_pool_acquire_rolls_back_on_init_failure_and_invalidates_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """初始化失败时必须递减 in_flight 并移除空占位，避免泄漏；invalidate_all 清理所有缓存。"""
    attempts = {"fail_book": 0}
    finalized: list[str] = []

    class FakeRag:
        def __init__(self, workspace: str, should_fail: bool = False) -> None:
            self.workspace = workspace
            self.should_fail = should_fail

        async def initialize_storages(self) -> None:
            if self.should_fail:
                raise RuntimeError("boom during init")

        async def finalize_storages(self) -> None:
            finalized.append(self.workspace)

    def fake_build(workspace: str = ""):
        if workspace == "fail_book":
            attempts["fail_book"] += 1
            return FakeRag(workspace, should_fail=(attempts["fail_book"] == 1))
        return FakeRag(workspace, should_fail=False)

    monkeypatch.setattr("src.graph_builder._build_rag", fake_build)

    pool = RagPool(max_size=4)
    # 首次初始化失败 -> 抛错且池中不遗留占位 entry
    with pytest.raises(RuntimeError, match="boom during init"):
        await pool.acquire("fail_book")
    assert "fail_book" not in pool._pool

    # 重试同一 workspace -> 正常初始化成功
    rag_ok = await pool.acquire("fail_book")
    assert rag_ok.workspace == "fail_book"
    assert pool._pool["fail_book"].in_flight == 1
    await pool.release("fail_book")
    assert pool._pool["fail_book"].in_flight == 0

    # 再缓存另一本书，然后 invalidate_all() 全部清空并 finalize
    await pool.acquire("book_b")
    await pool.release("book_b")
    assert set(pool._pool.keys()) == {"fail_book", "book_b"}

    await pool.invalidate_all()
    assert len(pool._pool) == 0
    assert set(finalized) == {"fail_book", "book_b"}


# ---------- 2. db.py Schema 缓存与 tmp_path 隔离 ----------


def test_db_schema_cached_across_get_conn_and_isolated_per_tmp_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一 DB 路径多次 get_conn 仅执行一次建表 DDL；切换到新 tmp_path 自动初始化新库。"""
    dir_a = tmp_path / "sess_a"
    dir_b = tmp_path / "sess_b"
    monkeypatch.setattr(settings, "session_dir", dir_a)

    # 第一次进入 get_conn 会初始化 dir_a 并将 resolved 路径记入 _initialized_dbs
    with db.get_conn() as conn:
        tables = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    assert {"sessions", "messages", "ingest_tasks"}.issubset(tables)
    resolved_a = (dir_a / db.DB_FILENAME).resolve()
    assert resolved_a in db._initialized_dbs

    # 验证后续对 dir_a 的 get_conn 不会再调用 executescript
    orig_connect_with_path = db._connect_with_path
    ddl_calls = {"count": 0}

    class CountingConnProxy:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def executescript(self, sql: str):
            ddl_calls["count"] += 1
            return self._inner.executescript(sql)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    def wrapped_connect():
        resolved, conn, existed = orig_connect_with_path()
        return resolved, CountingConnProxy(conn), existed

    monkeypatch.setattr(db, "_connect_with_path", wrapped_connect)

    # dir_a 已缓存：连续两次 get_conn 不触发任何 executescript
    with db.get_conn() as c1:
        c1.execute("SELECT 1").fetchone()
    with db.get_conn() as c2:
        c2.execute("SELECT 1").fetchone()
    assert ddl_calls["count"] == 0

    # 切换到全新 tmp_path dir_b：首次触发 1 次 executescript，第二次 0 次
    monkeypatch.setattr(settings, "session_dir", dir_b)
    with db.get_conn() as c3:
        c3.execute("SELECT COUNT(*) FROM sessions").fetchone()
    assert ddl_calls["count"] == 1

    with db.get_conn() as c4:
        c4.execute("SELECT COUNT(*) FROM ingest_tasks").fetchone()
    assert ddl_calls["count"] == 1


# ---------- 3. remote_models 共享客户端重置 ----------


async def test_remote_models_reset_remote_clients() -> None:
    cli1 = remote_models._get_rerank_client()
    assert cli1 is remote_models._get_rerank_client()
    assert not cli1.is_closed

    await remote_models.reset_remote_clients()
    assert cli1.is_closed
    assert remote_models._rerank_client is None

    cli2 = remote_models._get_rerank_client()
    assert cli2 is not cli1
    await remote_models.reset_remote_clients()


# ---------- 4. 章节加载、句边界切块、BM25 元数据与旧表迁移 ----------


def test_section_loading_and_sentence_boundary_chunking(tmp_path: Path) -> None:
    """load_book_sections 提取章节元数据；split_into_chunks 优先在段落/句末切分。"""
    md = tmp_path / "demo.md"
    md.write_text(
        "# 第一章 寒山初雪\n\n"
        "林致远在苍麓山顶搭建了第一座观测亭。那年冬天风雪极大，仪器箱结了厚霜。\n\n"
        "# 第二章 星海连线\n\n"
        "五十年后，顾岚带队在西脊建成了青墨之眼望远镜。角分辨率达到 0.018 角秒。\n",
        encoding="utf-8",
    )
    sections = loader.load_book_sections(md)
    assert len(sections) == 2
    assert sections[0]["chapter"] == "第一章 寒山初雪"
    assert sections[1]["chapter"] == "第二章 星海连线"

    chunks = loader.split_sections_into_chunks(sections, chunk_size=120, overlap=20)
    assert len(chunks) >= 2
    assert chunks[0]["chapter"] == "第一章 寒山初雪"
    assert chunks[0]["chunk_id"] == "bm25-0"
    assert chunks[-1]["chapter"] == "第二章 星海连线"

    # 句边界切块：不应在句中硬切断
    long_text = (
        "第一句介绍了青墨天文台的建立背景与选址过程。"
        "第二句记录了陈嘉铭捐赠四万八千银元的历史细节。"
        "第三句详细描述了耶拿工坊磨制的墨镜一号口径参数。"
    )
    pieces = loader.split_into_chunks(long_text, chunk_size=36, overlap=6)
    assert len(pieces) >= 2
    assert pieces[0].endswith("。")


def test_bm25_preserves_chapter_page_and_migrates_legacy_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BM25 索引保留 chapter/page 元数据，且可无损迁移旧版 3 列 bm25.db。"""
    monkeypatch.setattr(settings, "working_dir", tmp_path)

    # 1) 新版结构化索引
    structured = [
        {
            "chunk_id": "bm25-0",
            "content": "墨镜一号 ZEISS-37B 折射望远镜口径 420 毫米，焦距 6300 毫米。",
            "chapter": "第一章 寒山奠基",
            "page": 12,
        },
        {
            "chunk_id": "bm25-1",
            "content": "青墨干涉阵由 16 面天线组成，观测 1420.405 MHz 氢谱线。",
            "chapter": "第二章 射电阵列",
            "page": 45,
        },
    ]
    assert bm25_index.index_book_chunks("obs.md", structured) == 2
    hits = bm25_index.search_bm25("obs.md", "ZEISS-37B 墨镜一号 口径", top_k=2)
    assert len(hits) >= 1
    assert hits[0]["chapter"] == "第一章 寒山奠基"
    assert hits[0]["page"] == 12
    assert "term_coverage" in hits[0]
    assert "raw_bm25" in hits[0]
    assert 0.0 < hits[0]["score"] <= 1.0

    # 2) 旧版 3 列 bm25.db 自动无损迁移
    legacy_dir = tmp_path / "legacy.txt"
    legacy_dir.mkdir(parents=True)
    legacy_db = legacy_dir / "bm25.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        "CREATE VIRTUAL TABLE chunks_fts USING fts5(chunk_id UNINDEXED, raw_text UNINDEXED, tokens, tokenize='unicode61')"
    )
    txt = "红岸基地建在大兴安岭雷达峰顶。"
    conn.execute(
        "INSERT INTO chunks_fts (chunk_id, raw_text, tokens) VALUES (?, ?, ?)",
        ("bm25-0", txt, bm25_index.tokenize_for_fts(txt)),
    )
    conn.commit()
    conn.close()

    migrated_hits = bm25_index.search_bm25("legacy.txt", "红岸基地 雷达峰", top_k=2)
    assert len(migrated_hits) == 1
    assert "雷达峰" in migrated_hits[0]["content"]
    assert migrated_hits[0]["chapter"] is None
    assert migrated_hits[0]["page"] is None


# ---------- 5. 校准 BM25 分数 + 拒答护栏防绕过 + 富引用与上下文预算 ----------


async def test_calibrated_bm25_and_refusal_guard_blocks_bigram_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """共享常见中文二元词的越界问题（即使开启 BM25 补强）仍必须被硬拒答拦截。"""
    monkeypatch.setattr(settings, "working_dir", tmp_path)
    monkeypatch.setattr(settings, "enable_bm25_supplement", True)
    monkeypatch.setattr(settings, "hard_refuse_threshold", 0.3)

    # 建一本足够多块的书，含“望远镜 / 主镜 / 观测”等天文词汇
    chunks = [
        "第一章：林致远在苍麓山建立了青墨天文台，安装 ZEISS-37B 折射望远镜。",
        "第二章：陆清扬在玄霜谷部署了青墨干涉阵与 CryoHEMT-68 低温放大器。",
        "第三章：苏砚研发了 QingMo-Echelle Mk.II 光谱仪，用于探测系外行星 QM-204b。",
        "第四章：顾岚团队建成青墨之眼 4.8 米主镜，配备 36 块子镜与自适应光学系统。",
        "第五章：2024 年开展跨洲际联测并发布苍麓开放星图宪章，开放全部科学数据。",
        "附录一：观测日志记录了苍麓山四季气象与大气视宁度变化规律。",
        "附录二：台站供电、液氮循环与光纤时钟同步维护手册。",
        "附录三：青墨天文台历任台长与主要工程师名录。",
    ]
    bm25_index.index_book_chunks("obs.md", chunks)

    # 越界对抗问题：共享“望远镜 / 主镜”等 bigram，但与本书无关
    adv_q = "哈勃太空望远镜在1990年发射升空后如何修复主镜球面像差故障？"
    bm25_hits = bm25_index.search_bm25("obs.md", adv_q, top_k=5)
    # 即使有零星 bigram 命中，term_coverage 和校准分也极低，不能绕过拒答护栏
    assert query._passes_refusal_guard({}, bm25_hits) is False

    # LightRAG 显式返回低分时，弱 BM25 也不得绕过拒答
    low_lr_data = {
        "chunks": [{"content": "无关段落", "rerank_score": 0.10}],
        "references": [{"reference_id": "c1", "file_path": "obs.md", "score": 0.10}],
    }
    weak_bm25 = [{"chunk_id": "b1", "content": "x", "score": 0.35, "term_coverage": 0.2}]
    assert query._passes_refusal_guard(low_lr_data, weak_bm25) is False

    # 真正高覆盖且达标的强 BM25 证据允许救援
    strong_bm25 = [{"chunk_id": "b2", "content": "y", "score": 0.65, "term_coverage": 0.75}]
    assert query._passes_refusal_guard(low_lr_data, strong_bm25) is True


async def test_ask_enriches_references_dedups_and_enforces_context_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证去重、max_context_chars 预算控制、富引用 snippet/chapter/page 与 [1] 标注指令。"""
    monkeypatch.setattr(settings, "working_dir", tmp_path)
    monkeypatch.setattr(settings, "enable_bm25_supplement", True)
    monkeypatch.setattr(settings, "hard_refuse_threshold", 0.2)
    monkeypatch.setattr(settings, "max_context_chars", 900)

    shared_text = "林致远于1937年在苍麓山松林垭口建台，海拔3280米。" + ("背景细节。" * 40)
    extra_bm25_text = "陈嘉铭捐赠了四万八千银元支持青墨天文台建设。" + ("资助明细。" * 40)
    bm25_index.index_book_chunks(
        "obs.md",
        [
            {"chunk_id": "bm25-0", "content": shared_text, "chapter": "第一章", "page": 3},
            {"chunk_id": "bm25-1", "content": extra_bm25_text, "chapter": "第一章", "page": 4},
        ],
    )

    class FakeRag:
        async def aquery_data(self, q, param=None):
            return {
                "data": {
                    "entities": [{"entity_name": "林致远", "description": "青墨天文台创始人"}],
                    "relationships": [{"src_id": "林致远", "tgt_id": "青墨天文台", "description": "筹建"}],
                    "chunks": [
                        {
                            "reference_id": "g1",
                            "content": shared_text,
                            "chapter": "第一章",
                            "page": 3,
                            "rerank_score": 0.88,
                        }
                    ],
                    "references": [{"reference_id": "g1", "file_path": "obs.md", "score": 0.88}],
                }
            }

    class FakePool:
        async def acquire(self, book):
            return FakeRag()

        async def release(self, book):
            pass

    captured_prompts: dict = {}

    async def fake_query_llm(prompt, system_prompt=None, history_messages=None, stream=False):
        captured_prompts["user"] = prompt
        captured_prompts["sys"] = system_prompt or ""
        return "林致远在1937年筹建青墨天文台[1]，陈嘉铭捐赠了银元[2]。"

    monkeypatch.setattr(query, "get_pool", AsyncMock(return_value=FakePool()))
    monkeypatch.setattr(query, "_get_query_llm", AsyncMock(return_value=fake_query_llm))
    monkeypatch.setattr(query, "_make_param", lambda mode, stream, history=None: {})

    res = await query.ask("林致远和陈嘉铭分别做了什么？", book="obs.md", mode="mix", deep_search=True)
    # 去重：shared_text 不应同时以 graph + bm25 重复出现
    snippets = [r["snippet"] for r in res["references"]]
    assert len(res["references"]) == 2
    assert res["references"][0]["index"] == 1
    assert res["references"][0]["source"] == "graph"
    assert res["references"][0]["chapter"] == "第一章"
    assert res["references"][0]["page"] == 3
    assert len(res["references"][0]["snippet"]) <= 220
    assert "林致远" in snippets[0]
    assert res["references"][1]["index"] == 2
    assert res["references"][1]["source"] == "bm25"
    assert res["references"][1]["page"] == 4

    # prompt 含编号指令且上下文区段受 max_context_chars 预算约束
    assert "[1]" in captured_prompts["sys"]
    assert "[1]" in captured_prompts["user"]
    # user_prompt 除去固定外壳后不超过预算 + 少量标题余量
    assert len(captured_prompts["user"]) < 1100

    # 返回完整观测元数据
    assert res["meta"]["mode"] == "mix"
    assert res["meta"]["refused"] is False
    assert res["meta"]["hit_chunks"] == 1


# ---------- 6. mix 模式、SSE refuse/meta 事件、X-Request-ID 与 /metrics/recent ----------


def test_query_and_chat_mix_mode_sse_refuse_meta_request_id_and_metrics(
    tmp_path: Path, session_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端测试 /query(mix)、/chat(mix, meta, refuse+session持久化)、X-Request-ID 与 /metrics/recent。"""
    monkeypatch.setattr(settings, "working_dir", tmp_path)
    ws = tmp_path / "obs.md"
    ws.mkdir()
    (ws / "kv_store_doc_status.json").write_text("{}", encoding="utf-8")

    # 1) /query 支持 mix 模式、返回 meta、透传自定义 X-Request-ID 并写入 /metrics/recent
    async def fake_ask(question, book, mode="hybrid", **kwargs):
        meta = {
            "book": book,
            "mode": mode,
            "refused": False,
            "total_ms": 12.5,
            "lightrag_ms": 5.0,
            "bm25_ms": 0.0,
            "ttft_ms": 7.5,
            "hit_chunks": 2,
            "bm25_hits": 0,
        }
        observability.record_query_trace(meta)
        return {"answer": "测试回答[1]", "references": [{"index": 1, "snippet": "原文"}], "meta": meta}

    monkeypatch.setattr("src.routers.query.ask", fake_ask)

    client = TestClient(api.app)
    r_q = client.post(
        "/query",
        json={"question": "测试问题", "book": "obs.md", "mode": "mix"},
        headers={"X-Request-ID": "req-test-001"},
    )
    assert r_q.status_code == 200, r_q.text
    assert r_q.headers.get("X-Request-ID") == "req-test-001"
    body = r_q.json()
    assert body["mode"] == "mix"
    assert body["meta"]["mode"] == "mix"

    # 未携带 X-Request-ID 时自动生成
    r_auto = client.get("/health")
    assert r_auto.status_code == 200
    assert len(r_auto.headers.get("X-Request-ID", "")) >= 8

    # /metrics/recent 包含刚刚记录的轨迹
    r_m = client.get("/metrics/recent?limit=5")
    assert r_m.status_code == 200
    traces = r_m.json()["traces"]
    assert any(t.get("request_id") == "req-test-001" and t.get("mode") == "mix" for t in traces)

    # 2) /chat (mix 模式) 正常流式发出 references / token / meta / done(meta)
    async def fake_stream_ok(question, book, mode="hybrid", **kwargs):
        yield {"type": "references", "content": [{"index": 1, "source": "graph", "snippet": "原文片段"}]}
        yield {"type": "token", "content": "你好"}
        yield {"type": "meta", "content": {"mode": mode, "refused": False, "total_ms": 20.0}}

    monkeypatch.setattr("src.routers.query.ask_stream", fake_stream_ok)
    r_chat = client.post("/chat", json={"question": "你好", "book": "obs.md", "mode": "mix"})
    assert r_chat.status_code == 200
    events = [
        json.loads(line[5:].strip())
        for line in r_chat.text.splitlines()
        if line.startswith("data:")
    ]
    evt_types = [e["type"] for e in events]
    assert evt_types == ["references", "token", "meta", "done"]
    assert events[-1]["meta"]["mode"] == "mix"

    # 3) /chat 拒答流式发出 refuse + meta(refused=True) + done(meta) 并持久化到会话
    s_resp = client.post("/sessions", json={"user_id": "u1", "book": "obs.md", "mode": "mix"})
    sid = s_resp.json()["id"]

    async def fake_stream_refuse(question, book, mode="hybrid", **kwargs):
        yield {"type": "refuse", "content": settings.hard_refuse_answer}
        yield {"type": "meta", "content": {"mode": mode, "refused": True, "total_ms": 8.0}}

    monkeypatch.setattr("src.routers.query.ask_stream", fake_stream_refuse)
    r_refuse = client.post(
        "/chat",
        json={
            "question": "越界问题",
            "book": "obs.md",
            "mode": "mix",
            "session_id": sid,
            "user_id": "u1",
        },
    )
    assert r_refuse.status_code == 200
    refuse_events = [
        json.loads(line[5:].strip())
        for line in r_refuse.text.splitlines()
        if line.startswith("data:")
    ]
    assert [e["type"] for e in refuse_events] == ["refuse", "meta", "done"]
    assert refuse_events[0]["content"] == settings.hard_refuse_answer
    assert refuse_events[1]["content"]["refused"] is True
    assert refuse_events[2]["meta"]["refused"] is True

    # 检查会话持久化：用户提问与助手拒答消息都应落盘
    sess_detail = client.get(f"/sessions/{sid}", params={"user_id": "u1"}).json()
    assert len(sess_detail["messages"]) == 2
    assert sess_detail["messages"][1]["role"] == "assistant"
    assert sess_detail["messages"][1]["content"] == settings.hard_refuse_answer


# ---------- 7. 静态前端契约烟雾测试 ----------


def test_frontend_static_contracts() -> None:
    """校验 static/index.html 与 static/app.js 的关键前后端接口与 XSS/鉴权契约。"""
    root = Path(__file__).resolve().parent.parent
    html = (root / "static" / "index.html").read_text(encoding="utf-8")
    js = (root / "static" / "app.js").read_text(encoding="utf-8")

    # index.html 契约
    assert "dompurify" in html.lower()
    assert 'value="mix"' in html
    assert 'id="admin-session-token"' in html
    assert 'id="st-auth-mode"' in html
    assert 'id="s-admin_api_token"' in html
    assert 'id="f-max_context_chars"' in html
    assert 'id="f-allow_private_test_urls"' in html

    # app.js 契约
    assert "s.id" in js
    assert "total_nodes" in js
    assert "total_relationships" in js
    assert "DOMPurify.sanitize" in js
    assert 'evt.type === "refuse"' in js
    assert 'evt.type === "meta"' in js
    assert "X-Admin-Token" in js
    assert "state.selectedNode.id" in js
    assert 'getVal("f-qdrant_url")' in js
    assert 'getVal("s-qdrant_api_key")' in js


# ---------- 8. CLI main.py 同步烟雾测试 ----------


def test_cli_documents_list_sync_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 `python main.py documents list` 同步调用不报 asyncio.run 错误。"""
    monkeypatch.setattr(settings, "working_dir", tmp_path)
    monkeypatch.setattr(settings, "log_dir", tmp_path / "logs")

    runner = CliRunner()
    res_empty = runner.invoke(cli_main.cli, ["documents", "list"])
    assert res_empty.exit_code == 0, res_empty.output
    assert "无文档" in res_empty.output

    # 放入一个模拟 workspace doc_status
    ws = tmp_path / "demo.md"
    ws.mkdir()
    (ws / "kv_store_doc_status.json").write_text(
        json.dumps(
            {
                "doc-1234567890abcdef": {
                    "file_path": "demo.md",
                    "status": "processed",
                    "chunks_count": 6,
                    "content_length": 2048,
                    "created_at": 1700000000,
                }
            }
        ),
        encoding="utf-8",
    )
    res_one = runner.invoke(cli_main.cli, ["documents", "list"])
    assert res_one.exit_code == 0, res_one.output
    assert "demo.md" in res_one.output
