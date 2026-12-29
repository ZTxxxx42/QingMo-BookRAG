"""查询接口：单次检索复用 + 硬拒答分数门槛 + SAG 启发式 BM25 证据补强。

核心重构要点：
1. **消除双重检索开销**：旧实现先调 ``aquery_data`` 探测，再调 ``aquery_llm`` 完整重跑检索
   （含关键词抽取 + 向量召回 + Rerank）。现改为单次 ``aquery_data`` 拿到实体/关系/原文块与引用后，
   直接校验拒答门槛并复用已召回上下文调用答复模型（Ollama Qwen）。
2. **补齐 ``hard_refuse_threshold`` 校验**：当召回结果带相关度/重排分数且最高分低于阈值时触发硬拒答。
3. **SAG 启发式 BM25 证据补强**：开启 ``deep_search`` 或主图谱召回偏弱时，调用本地 SQLite FTS5
   BM25 索引（支持多轮伪相关反馈追查）补充精确词项证据。
4. **Neo4j 异步复用 + 强制只读事务**：``cypher_query_async`` / ``graph_stats_async`` 走全局异步驱动。
"""
from __future__ import annotations

import inspect
import json
import logging
from typing import Any, AsyncIterator, Literal

from config import settings
from src.bm25_index import iterative_bm25_search
from src.neo4j_client import run_read_cypher, run_read_cypher_sync
from src.rag_pool import get_pool

logger = logging.getLogger("book_kg.query")

QueryMode = Literal["local", "global", "hybrid", "naive"]


def _make_param(mode: QueryMode, stream: bool, history: list[dict] | None = None):
    """统一构造 QueryParam，显式传入检索旋钮 + enable_rerank。"""
    from lightrag import QueryParam

    return QueryParam(
        mode=mode,
        stream=stream,
        enable_rerank=settings.enable_rerank,
        top_k=settings.top_k,
        chunk_top_k=settings.chunk_top_k,
        include_references=settings.include_references,
        response_type=settings.response_type,
        conversation_history=history or [],
    )


# ---------- A3：query 改写 / 分解（GLM，走 llm:extract 全局组）----------

_rewrite_llm = None
_query_llm = None


async def _get_rewrite_llm():
    """惰性构造 GLM 改写 LLM，接入 llm:extract 全局并发组。"""
    global _rewrite_llm
    if _rewrite_llm is None:
        from src.graph_builder import _make_glm_func

        fn = _make_glm_func()
        try:
            from lightrag.utils import priority_limit_async_func_call

            limiter = priority_limit_async_func_call(
                max_size=settings.global_extract_concurrency,
                concurrency_group="llm:extract",
            )
            fn = limiter(fn)
        except Exception:
            pass
        _rewrite_llm = fn
    return _rewrite_llm


async def _get_query_llm():
    """惰性构造答复 LLM（本地 Ollama Qwen），接入 llm:query 全局并发组。"""
    global _query_llm
    if _query_llm is None:
        from src.graph_builder import _make_qwen_func

        fn = _make_qwen_func()
        try:
            from lightrag.utils import priority_limit_async_func_call

            limiter = priority_limit_async_func_call(
                max_size=settings.global_query_concurrency,
                concurrency_group="llm:query",
            )
            fn = limiter(fn)
        except Exception:
            pass
        _query_llm = fn
    return _query_llm


async def _rewrite_query(question: str, history: list[dict] | None) -> str:
    """用 GLM 做指代消解 + 历史压缩：把带历史的追问改写成独立完整查询。"""
    if not history:
        return question
    glm = await _get_rewrite_llm()
    sys_prompt = (
        "你是查询改写助手。根据对话历史，把用户最新问题改写成一个独立、完整、无指代代词的"
        "检索查询。只输出改写后的查询，不要解释、不要引号。"
    )
    hist_text = "\n".join(
        f"{m.get('role', 'user')}: {m.get('content', '')}" for m in history[-6:]
    )
    prompt = f"对话历史:\n{hist_text}\n\n最新问题: {question}\n\n改写后的独立查询:"
    try:
        rewritten = await glm(prompt, system_prompt=sys_prompt)
        rewritten = (rewritten or "").strip().strip('"').strip("'").strip()
        if rewritten and 1 <= len(rewritten) <= settings.max_question_length:
            logger.info("query 改写: %r -> %r", question, rewritten)
            return rewritten
    except Exception as e:
        logger.warning("query 改写失败，回退原问题: %r", e)
    return question


def _extract_json_array(text: str) -> list | None:
    """从 LLM 输出里稳健提取 JSON 数组。"""
    import re

    if not text:
        return None
    s = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", s, re.S)
    if fence:
        s = fence.group(1).strip()
    try:
        v = json.loads(s)
        if isinstance(v, list):
            return v
    except json.JSONDecodeError:
        pass
    m = re.search(r"\[.*?\]", s, re.S)
    if m:
        try:
            v = json.loads(m.group(0))
            if isinstance(v, list):
                return v
        except json.JSONDecodeError:
            pass
    return None


async def _decompose_query(question: str) -> str:
    """用 GLM 把复杂问题拆成 2-4 个子问题并合并为一条扩展查询。"""
    glm = await _get_rewrite_llm()
    sys_prompt = (
        "你是查询分解助手。把用户问题拆成 2-4 个独立的子检索问题，覆盖问题的不同方面，"
        '用于知识图谱检索。输出 JSON 字符串数组，如 ["子问题1","子问题2"]。只输出 JSON。'
    )
    prompt = f"问题: {question}\n\n子问题(JSON 数组):"
    try:
        out = await glm(prompt, system_prompt=sys_prompt)
        subs = _extract_json_array(out)
        if subs:
            merged = " ; ".join(str(s).strip() for s in subs[:4] if str(s).strip())
            if merged:
                logger.info("query 分解: %r -> %r", question, merged)
                return merged
    except Exception as e:
        logger.warning("query 分解失败，回退原问题: %r", e)
    return question


async def _prepare_question(
    question: str, history: list[dict] | None, decompose: bool
) -> tuple[str, str]:
    """改写 + 分解统一入口，返回 ``(probe_q, retrieve_q)``。"""
    if not settings.enable_query_rewrite:
        return question, question
    q = question
    if history:
        q = await _rewrite_query(q, history)
    probe_q = q
    if decompose:
        q = await _decompose_query(q)
    return probe_q, q


def _hard_refuse() -> dict[str, Any]:
    return {"answer": settings.hard_refuse_answer, "references": []}


def _extract_max_score(data: dict[str, Any]) -> float | None:
    """从 aquery_data 返回的 chunks/references 中提取最高相关度/重排分数（若存在）。"""
    scores: list[float] = []
    for key in ("chunks", "references"):
        for item in data.get(key) or []:
            if not isinstance(item, dict):
                continue
            for sk in ("rerank_score", "relevance_score", "score"):
                val = item.get(sk)
                if isinstance(val, (int, float)):
                    scores.append(float(val))
                    break
    return max(scores) if scores else None


def _passes_refusal_guard(data: dict[str, Any], bm25_hits: list[dict[str, Any]]) -> bool:
    """统一硬拒答校验：同时检查命中条数（min_hit_count）与分数门槛（hard_refuse_threshold）。"""
    refs = data.get("references") or []
    chunks = data.get("chunks") or []
    hit_count = max(len(refs), len(chunks)) + len(bm25_hits)
    if hit_count < settings.min_hit_count:
        return False

    # 若主检索带有显式分数，则检查最高分是否达标（BM25 命中分也纳入评估）
    max_score = _extract_max_score(data)
    bm25_max = max((float(h.get("score", 0.0)) for h in bm25_hits), default=None)
    candidates = [s for s in (max_score, bm25_max) if s is not None]
    if candidates and max(candidates) < settings.hard_refuse_threshold:
        logger.info(
            "硬拒答触发（分数不足）: max_score=%.4f < threshold=%.4f",
            max(candidates), settings.hard_refuse_threshold,
        )
        return False
    return True


def _build_synthesis_prompts(
    question: str,
    data: dict[str, Any],
    bm25_hits: list[dict[str, Any]],
) -> tuple[str, str]:
    """将单次检索到的图谱实体/关系/原文块 + BM25 补强证据拼装为答复 prompt。"""
    sections: list[str] = []

    entities = data.get("entities") or []
    if entities:
        lines = []
        for e in entities[:20]:
            if isinstance(e, dict):
                name = e.get("entity_name") or e.get("name") or e.get("id") or ""
                desc = e.get("description") or ""
                if name:
                    lines.append(f"- {name}: {desc}" if desc else f"- {name}")
        if lines:
            sections.append("### 知识图谱实体\n" + "\n".join(lines))

    relations = data.get("relationships") or []
    if relations:
        lines = []
        for r in relations[:20]:
            if isinstance(r, dict):
                src = r.get("src_id") or r.get("source") or ""
                tgt = r.get("tgt_id") or r.get("target") or ""
                desc = r.get("description") or r.get("keywords") or ""
                if src and tgt:
                    lines.append(f"- {src} -> {tgt}: {desc}")
        if lines:
            sections.append("### 知识图谱关系\n" + "\n".join(lines))

    chunks = data.get("chunks") or []
    if chunks:
        lines = []
        for i, c in enumerate(chunks[: settings.chunk_top_k], 1):
            text = c.get("content", "") if isinstance(c, dict) else str(c)
            if text.strip():
                lines.append(f"[{i}] {text.strip()}")
        if lines:
            sections.append("### 原文检索片段\n" + "\n".join(lines))

    if bm25_hits:
        lines = []
        for i, h in enumerate(bm25_hits, 1):
            hop_tag = " (二跳追查)" if h.get("hop") == 2 else ""
            lines.append(f"[BM25-{i}{hop_tag}] {h['content'].strip()}")
        sections.append("### 精确词项证据（BM25 补强）\n" + "\n".join(lines))

    context_block = "\n\n".join(sections) if sections else "（无可用上下文）"

    lang_directive = (
        "必须全部使用简体中文回复，无论问题或上下文是何种语言；严禁中英混杂（专有名词可保留原文）。"
        if settings.language.lower() == "chinese"
        else f"You MUST respond strictly in {settings.language}."
    )
    sys_prompt = (
        "你是严谨的书籍知识图谱问答助手。仅根据下方提供的知识图谱实体、关系与原文证据回答用户问题，"
        "不得编造未出现在证据中的事实；若证据不足请明确说明。"
        f"回答格式要求：{settings.response_type}。{lang_directive}"
    )
    user_prompt = f"参考证据如下：\n\n{context_block}\n\n---\n用户问题：{question}\n\n请基于以上证据作答："
    return sys_prompt, user_prompt


async def _retrieve_once(
    rag: Any,
    book: str,
    probe_q: str,
    retrieve_q: str,
    mode: QueryMode,
    deep_search: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """单次检索入口：拿到完整 context + references，按需触发 BM25 证据补强。"""
    param = _make_param(mode, stream=False)
    res_probe = await rag.aquery_data(probe_q, param=param)
    data = res_probe.get("data", {}) if isinstance(res_probe, dict) else {}

    if retrieve_q != probe_q:
        res_retr = await rag.aquery_data(retrieve_q, param=param)
        data_retr = res_retr.get("data", {}) if isinstance(res_retr, dict) else {}
        if len(data_retr.get("references") or []) > len(data.get("references") or []):
            data = data_retr

    refs = list(data.get("references") or [])
    bm25_hits: list[dict[str, Any]] = []

    # SAG 启发式补强：开启 deep_search 或主检索命中不足时，调用本地 FTS5 BM25 补强
    need_bm25 = settings.enable_bm25_supplement and (
        deep_search or len(refs) < settings.min_hit_count
    )
    if need_bm25:
        bm25_hits = iterative_bm25_search(
            book=book,
            query=probe_q,
            top_k=5,
            max_hops=2 if deep_search else 1,
        )
        if bm25_hits:
            existing_ids = {r.get("reference_id") for r in refs if isinstance(r, dict)}
            for h in bm25_hits:
                if h["chunk_id"] not in existing_ids:
                    refs.append({
                        "reference_id": h["chunk_id"],
                        "file_path": h["file_path"],
                        "source": "bm25",
                        "score": h["score"],
                    })

    return data, refs, bm25_hits


async def ask(
    question: str,
    book: str,
    mode: QueryMode = "hybrid",
    stream: bool = False,
    history: list[dict] | None = None,
    decompose: bool = False,
    deep_search: bool = False,
) -> dict[str, Any]:
    """对指定书的图谱提问（单次检索 + 硬拒答校验 + 直接复用上下文生成）。"""
    probe_q, retrieve_q = await _prepare_question(question, history, decompose)
    pool = await get_pool()
    rag = await pool.acquire(book)
    try:
        data, refs, bm25_hits = await _retrieve_once(
            rag, book, probe_q, retrieve_q, mode, deep_search
        )
        if not _passes_refusal_guard(data, bm25_hits):
            return _hard_refuse()

        sys_prompt, user_prompt = _build_synthesis_prompts(probe_q, data, bm25_hits)
        query_llm = await _get_query_llm()
        content = await query_llm(
            user_prompt,
            system_prompt=sys_prompt,
            history_messages=history or [],
            stream=False,
        )
        content = (content or "").strip()
        if not content:
            return _hard_refuse()
        return {"answer": content, "references": refs}
    finally:
        await pool.release(book)


async def ask_stream(
    question: str,
    book: str,
    mode: QueryMode = "hybrid",
    history: list[dict] | None = None,
    decompose: bool = False,
    deep_search: bool = False,
) -> AsyncIterator[dict[str, Any]]:
    """流式问答生成器（单次检索 + 硬拒答校验 + 直接复用上下文流式生成）。"""
    probe_q, retrieve_q = await _prepare_question(question, history, decompose)
    pool = await get_pool()
    rag = await pool.acquire(book)
    try:
        data, refs, bm25_hits = await _retrieve_once(
            rag, book, probe_q, retrieve_q, mode, deep_search
        )
        if not _passes_refusal_guard(data, bm25_hits):
            yield {"type": "refuse", "content": settings.hard_refuse_answer}
            return

        if refs:
            yield {"type": "references", "content": refs}

        sys_prompt, user_prompt = _build_synthesis_prompts(probe_q, data, bm25_hits)
        query_llm = await _get_query_llm()
        resp = await query_llm(
            user_prompt,
            system_prompt=sys_prompt,
            history_messages=history or [],
            stream=True,
        )
        if inspect.isasyncgen(resp) or hasattr(resp, "__aiter__"):
            emitted = False
            async for chunk in resp:
                if chunk:
                    emitted = True
                    yield {"type": "token", "content": chunk}
            if not emitted:
                yield {"type": "refuse", "content": settings.hard_refuse_answer}
        else:
            text = str(resp or "").strip()
            if text:
                yield {"type": "token", "content": text}
            else:
                yield {"type": "refuse", "content": settings.hard_refuse_answer}
    finally:
        await pool.release(book)


# ---------- Neo4j Cypher & 统计（异步复用池 + 同步 CLI 兼容）----------

async def cypher_query_async(cypher: str, book: str | None = None) -> list[dict]:
    """异步执行只读 Cypher（复用全局 AsyncGraphDatabase.driver，强制 READ 事务）。"""
    return await run_read_cypher(cypher)


def cypher_query(cypher: str, book: str | None = None) -> list[dict]:
    """同步只读 Cypher（供 CLI 兼容调用，同样强制 READ 事务）。"""
    return run_read_cypher_sync(cypher)


async def graph_stats_async(book: str | None = None) -> dict:
    """异步查看图谱统计。"""
    if book:
        label = book.replace("`", "``")
        records = await run_read_cypher(f"MATCH (n:`{label}`) RETURN count(n) AS c")
        nodes = records[0]["c"] if records else 0
        rel_records = await run_read_cypher(
            f"MATCH (n:`{label}`)-[r]->() RETURN count(r) AS c"
        )
        rels = rel_records[0]["c"] if rel_records else 0
        return {
            "node_counts_by_label": {book: nodes},
            "total_nodes": nodes,
            "total_relationships": rels,
        }

    records = await run_read_cypher(
        """
        MATCH (n) WITH labels(n) AS lbls, count(*) AS cnt
        UNWIND lbls AS label
        RETURN label, sum(cnt) AS count
        """
    )
    rel_count = await run_read_cypher("MATCH ()-[r]->() RETURN count(r) AS c")
    rel_total = rel_count[0]["c"] if rel_count else 0

    nodes = {r["label"]: r["count"] for r in records}
    return {
        "node_counts_by_label": nodes,
        "total_nodes": sum(nodes.values()),
        "total_relationships": rel_total,
    }


def graph_stats(book: str | None = None) -> dict:
    """同步图谱统计（供 CLI 兼容调用）。"""
    if book:
        label = book.replace("`", "``")
        records = run_read_cypher_sync(f"MATCH (n:`{label}`) RETURN count(n) AS c")
        nodes = records[0]["c"] if records else 0
        rel_records = run_read_cypher_sync(
            f"MATCH (n:`{label}`)-[r]->() RETURN count(r) AS c"
        )
        rels = rel_records[0]["c"] if rel_records else 0
        return {
            "node_counts_by_label": {book: nodes},
            "total_nodes": nodes,
            "total_relationships": rels,
        }

    records = run_read_cypher_sync(
        """
        MATCH (n) WITH labels(n) AS lbls, count(*) AS cnt
        UNWIND lbls AS label
        RETURN label, sum(cnt) AS count
        """
    )
    rel_count = run_read_cypher_sync("MATCH ()-[r]->() RETURN count(r) AS c")
    rel_total = rel_count[0]["c"] if rel_count else 0

    nodes = {r["label"]: r["count"] for r in records}
    return {
        "node_counts_by_label": nodes,
        "total_nodes": sum(nodes.values()),
        "total_relationships": rel_total,
    }
