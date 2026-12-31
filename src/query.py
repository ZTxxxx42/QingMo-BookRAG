"""查询接口：单次检索复用 + 校准硬拒答 + SAG 启发式 BM25 证据补强 + 可观测追踪。

核心能力：
1. **消除双重检索开销**：单次 ``aquery_data`` 获取实体/关系/原文块与引用后，校验拒答门槛并
   直接复用去重与预算裁剪后的证据上下文调用答复模型。
2. **严格硬拒答门槛**：LightRAG 返回显式低分时，不被弱 BM25 覆盖；仅当 BM25 同时满足高词项
   覆盖率（``term_coverage >= 0.5``）与校准分数达标时方允许救援。
3. **证据去重 + 预算裁剪 + 编号引用**：对 LightRAG 与 BM25 证据按规范化前缀哈希去重，按
   ``settings.max_context_chars`` 控制上下文预算，提供 `[1]`、`[2]` 行内引用及富元数据出参。
4. **可观测性追踪**：记录各阶段耗时（rewrite/lightrag/bm25/ttft/total）与命中统计，通过
   ``ask()["meta"]`` / ``ask_stream()`` 的 ``meta`` 事件返回并异步上报 ``src.observability``。
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, AsyncIterator, Literal

from config import settings
from src.bm25_index import iterative_bm25_search
from src.neo4j_client import run_read_cypher, run_read_cypher_sync
from src.rag_pool import get_pool

logger = logging.getLogger("book_kg.query")

QueryMode = Literal["local", "global", "hybrid", "naive", "mix"]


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


def reset_llm_caches() -> None:
    """重置惰性缓存的改写/答复 LLM callable（配置热更新时调用）。"""
    global _rewrite_llm, _query_llm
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
    """惰性构造答复 LLM（本地 Ollama / 云端模型），接入 llm:query 全局并发组。"""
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
    """用抽取 LLM 做指代消解 + 历史压缩：把带历史的追问改写成独立完整查询。"""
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
    """把复杂问题拆成 2-4 个子问题并合并为一条扩展查询。"""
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


def _record_trace_safely(meta: dict[str, Any]) -> None:
    """防御性上报查询追踪指标（observability 模块缺失或异常时不阻断主链路）。"""
    try:
        from src.observability import record_query_trace

        record_query_trace(meta)
    except ImportError:
        pass
    except Exception as e:
        logger.debug("record_query_trace 忽略异常: %r", e)


def _hard_refuse(meta: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"answer": settings.hard_refuse_answer, "references": []}
    if meta is not None:
        out["meta"] = meta
    return out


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
    """统一硬拒答校验：检查命中条数与校准分数门槛，防止弱 BM25 绕过低分拒答。"""
    refs = data.get("references") or []
    chunks = data.get("chunks") or []
    hit_count = max(len(refs), len(chunks)) + len(bm25_hits)
    if hit_count < settings.min_hit_count:
        return False

    max_score = _extract_max_score(data)
    threshold = settings.hard_refuse_threshold

    if max_score is not None:
        if max_score >= threshold:
            return True
        # LightRAG 已给出显式低分：仅当 BM25 存在高词项覆盖且分数达标的强证据时允许救援
        has_strong_bm25 = any(
            float(h.get("score", 0.0)) >= threshold
            and float(h.get("term_coverage", 0.0)) >= 0.5
            for h in bm25_hits
        )
        if has_strong_bm25:
            return True
        logger.info(
            "硬拒答触发（主检索分数不足且无强 BM25 救援）: max_score=%.4f < threshold=%.4f",
            max_score, threshold,
        )
        return False

    # LightRAG 未返回显式分数（或为空）：若有 BM25 证据则要求分数与覆盖率达标
    if bm25_hits:
        max_bm25 = max(float(h.get("score", 0.0)) for h in bm25_hits)
        if max_bm25 < threshold:
            logger.info(
                "硬拒答触发（BM25 分数不足）: max_bm25=%.4f < threshold=%.4f",
                max_bm25, threshold,
            )
            return False
        has_cov_key = any("term_coverage" in h for h in bm25_hits)
        if has_cov_key:
            has_good_cov = any(
                float(h.get("score", 0.0)) >= threshold
                and float(h.get("term_coverage", 0.0)) >= 0.4
                for h in bm25_hits
            )
            if not has_good_cov:
                logger.info("硬拒答触发（BM25 词项覆盖率不足）: hits=%d", len(bm25_hits))
                return False

    return True


def _dedup_key(text: str) -> str:
    """规范化文本前缀哈希，用于 LightRAG 与 BM25 证据去重。"""
    norm = re.sub(r"\s+", " ", (text or "").strip()).lower()
    if not norm:
        return ""
    return hashlib.sha1(norm[:160].encode("utf-8")).hexdigest()


def _extract_item_score(item: dict[str, Any]) -> float | None:
    for sk in ("rerank_score", "relevance_score", "score"):
        val = item.get(sk)
        if isinstance(val, (int, float)):
            return round(float(val), 4)
    return None


def _merge_evidence_and_references(
    book: str,
    data: dict[str, Any],
    bm25_hits: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """合并并去重 LightRAG chunks/references 与 BM25 证据，生成编号一致的证据列表与富引用列表。"""
    raw_chunks = list(data.get("chunks") or [])[: settings.chunk_top_k]
    raw_refs = [r for r in (data.get("references") or []) if isinstance(r, dict)]

    ref_by_id: dict[str, dict[str, Any]] = {}
    for r in raw_refs:
        rid = str(r.get("reference_id") or "")
        if rid and rid not in ref_by_id:
            ref_by_id[rid] = r

    used_ref_ids: set[str] = set()
    seen_text_keys: set[str] = set()
    seen_chunk_ids: set[str] = set()
    evidence: list[dict[str, Any]] = []

    # 1) LightRAG 图谱/向量召回原文块
    for idx, c in enumerate(raw_chunks):
        if isinstance(c, dict):
            content = str(c.get("content") or "").strip()
            rid = str(c.get("reference_id") or c.get("chunk_id") or "")
            matched_ref = ref_by_id.get(rid)
            if matched_ref is None and idx < len(raw_refs):
                cand = raw_refs[idx]
                cand_id = str(cand.get("reference_id") or "")
                if cand_id not in used_ref_ids:
                    matched_ref = cand
            matched_ref = matched_ref or {}
            final_rid = rid or str(matched_ref.get("reference_id") or f"graph-{idx + 1}")
            file_path = str(c.get("file_path") or matched_ref.get("file_path") or book)
            chapter = c.get("chapter") or matched_ref.get("chapter") or None
            page = c.get("page") if c.get("page") is not None else matched_ref.get("page")
            score = _extract_item_score(c)
            if score is None:
                score = _extract_item_score(matched_ref)
        else:
            content = str(c or "").strip()
            matched_ref = raw_refs[idx] if idx < len(raw_refs) else {}
            final_rid = str(matched_ref.get("reference_id") or f"graph-{idx + 1}")
            file_path = str(matched_ref.get("file_path") or book)
            chapter = matched_ref.get("chapter") or None
            page = matched_ref.get("page")
            score = _extract_item_score(matched_ref)

        if not content:
            continue
        tkey = _dedup_key(content)
        if tkey and tkey in seen_text_keys:
            continue
        if tkey:
            seen_text_keys.add(tkey)
        seen_chunk_ids.add(final_rid)
        if matched_ref.get("reference_id"):
            used_ref_ids.add(str(matched_ref["reference_id"]))

        evidence.append({
            "reference_id": final_rid,
            "file_path": file_path,
            "chapter": chapter,
            "page": page,
            "content": content,
            "snippet": content[:220],
            "source": "graph",
            "hop": 1,
            "score": score,
        })

    # 2) 保留未绑定到 chunk 的孤立 LightRAG references（防止 mock 或精简返回丢失引用）
    for idx, r in enumerate(raw_refs):
        rid = str(r.get("reference_id") or f"ref-{idx + 1}")
        if rid in used_ref_ids or rid in seen_chunk_ids:
            continue
        seen_chunk_ids.add(rid)
        snippet = str(r.get("snippet") or r.get("content") or "").strip()[:220]
        evidence.append({
            "reference_id": rid,
            "file_path": str(r.get("file_path") or book),
            "chapter": r.get("chapter") or None,
            "page": r.get("page"),
            "content": str(r.get("content") or "").strip(),
            "snippet": snippet,
            "source": str(r.get("source") or "graph"),
            "hop": int(r.get("hop") or 1),
            "score": _extract_item_score(r),
        })

    # 3) BM25 补强证据（按规范化前缀哈希与 chunk_id 去重）
    for idx, h in enumerate(bm25_hits):
        content = str(h.get("content") or "").strip()
        if not content:
            continue
        rid = str(h.get("chunk_id") or f"bm25-{idx + 1}")
        tkey = _dedup_key(content)
        if rid in seen_chunk_ids or (tkey and tkey in seen_text_keys):
            continue
        seen_chunk_ids.add(rid)
        if tkey:
            seen_text_keys.add(tkey)
        evidence.append({
            "reference_id": rid,
            "file_path": str(h.get("file_path") or book),
            "chapter": h.get("chapter") or None,
            "page": h.get("page"),
            "content": content,
            "snippet": content[:220],
            "source": "bm25",
            "hop": int(h.get("hop") or 1),
            "score": _extract_item_score(h),
        })

    # 4) 统一赋予 1-based 编号，prompt 内 [1]/[2] 与前端 references 一一对应
    enriched_refs: list[dict[str, Any]] = []
    for i, item in enumerate(evidence, 1):
        item["index"] = i
        enriched_refs.append({
            "index": i,
            "reference_id": item["reference_id"],
            "file_path": item["file_path"],
            "chapter": item["chapter"],
            "page": item["page"],
            "snippet": item["snippet"],
            "source": item["source"],
            "hop": item["hop"],
            "score": item["score"],
        })

    return evidence, enriched_refs


def _truncate_section_lines(header: str, lines: list[str], char_budget: int) -> str:
    """在给定字符预算内拼装段落行，避免超出 max_context_chars。"""
    if not lines or char_budget <= len(header) + 16:
        return ""
    acc = [header]
    used = len(header)
    for line in lines:
        add_len = len(line) + 1
        if used + add_len <= char_budget:
            acc.append(line)
            used += add_len
        else:
            remain = char_budget - used - 4
            if remain >= 40:
                acc.append(line[:remain].rstrip() + "...")
            break
    return "\n".join(acc) if len(acc) > 1 else ""


def _build_synthesis_prompts(
    question: str,
    data: dict[str, Any],
    bm25_hits: list[dict[str, Any]],
    evidence: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """将去重后的图谱实体/关系与编号原文证据按 max_context_chars 预算拼装为答复 prompt。"""
    budget = max(800, int(getattr(settings, "max_context_chars", 12000) or 12000))
    sections: list[str] = []
    used_chars = 0

    entities = data.get("entities") or []
    if entities:
        ent_lines = []
        for e in entities[:20]:
            if isinstance(e, dict):
                name = e.get("entity_name") or e.get("name") or e.get("id") or ""
                desc = e.get("description") or ""
                if name:
                    ent_lines.append(f"- {name}: {desc}" if desc else f"- {name}")
        ent_block = _truncate_section_lines("### 知识图谱实体", ent_lines, int(budget * 0.22))
        if ent_block:
            sections.append(ent_block)
            used_chars += len(ent_block) + 2

    relations = data.get("relationships") or []
    if relations:
        rel_lines = []
        for r in relations[:20]:
            if isinstance(r, dict):
                src = r.get("src_id") or r.get("source") or ""
                tgt = r.get("tgt_id") or r.get("target") or ""
                desc = r.get("description") or r.get("keywords") or ""
                if src and tgt:
                    rel_lines.append(f"- {src} -> {tgt}: {desc}")
        rel_block = _truncate_section_lines("### 知识图谱关系", rel_lines, int(budget * 0.22))
        if rel_block:
            sections.append(rel_block)
            used_chars += len(rel_block) + 2

    # 若外部未传入已合并证据列表，则现场合并（保持直接单测 _build_synthesis_prompts 兼容）
    if evidence is None:
        evidence, _ = _merge_evidence_and_references("", data, bm25_hits)

    chunk_lines: list[str] = []
    for item in evidence:
        content = (item.get("content") or "").strip()
        if not content:
            continue
        idx = item.get("index", len(chunk_lines) + 1)
        loc_parts: list[str] = []
        if item.get("chapter"):
            loc_parts.append(str(item["chapter"]))
        if item.get("page") is not None:
            loc_parts.append(f"P.{item['page']}")
        if item.get("source") == "bm25":
            loc_parts.append("BM25二跳" if item.get("hop") == 2 else "BM25")
        prefix = f"[{idx}] ({' · '.join(loc_parts)}) " if loc_parts else f"[{idx}] "
        chunk_lines.append(prefix + content)

    remaining_budget = max(400, budget - used_chars)
    chunk_block = _truncate_section_lines("### 参考原文证据（带编号）", chunk_lines, remaining_budget)
    if chunk_block:
        sections.append(chunk_block)

    context_block = "\n\n".join(sections) if sections else "（无可用上下文）"
    if len(context_block) > budget:
        context_block = context_block[: budget - 3].rstrip() + "..."

    if settings.language.lower() == "chinese":
        lang_directive = (
            "必须全部使用简体中文回复，无论问题或上下文是何种语言；严禁中英混杂（专有名词可保留原文）。"
            "请在回答中对应事实后使用方括号编号（如 [1]、[2]）标注引用的参考原文证据。"
        )
    else:
        lang_directive = (
            f"You MUST respond strictly in {settings.language}. "
            "Cite supporting evidence inline using bracketed numbers like [1], [2]."
        )

    sys_prompt = (
        "你是严谨的书籍知识图谱问答助手。仅根据下方提供的知识图谱实体、关系与带编号的原文证据回答用户问题，"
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
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], float, float]:
    """单次检索入口：拿到完整 context + 去重编号证据与富引用，按需触发线程化 BM25 补强。"""
    t_lr0 = time.perf_counter()
    param = _make_param(mode, stream=False)
    res_probe = await rag.aquery_data(probe_q, param=param)
    data = res_probe.get("data", {}) if isinstance(res_probe, dict) else {}

    if retrieve_q != probe_q:
        res_retr = await rag.aquery_data(retrieve_q, param=param)
        data_retr = res_retr.get("data", {}) if isinstance(res_retr, dict) else {}
        if len(data_retr.get("references") or []) > len(data.get("references") or []):
            data = data_retr
    lightrag_ms = round((time.perf_counter() - t_lr0) * 1000, 2)

    refs_raw = data.get("references") or []
    bm25_hits: list[dict[str, Any]] = []
    bm25_ms = 0.0

    # SAG 启发式补强：开启 deep_search 或主检索命中不足时，放进线程池跑 FTS5 BM25 避免阻塞事件循环
    need_bm25 = settings.enable_bm25_supplement and (
        deep_search or len(refs_raw) < settings.min_hit_count
    )
    if need_bm25:
        t_bm0 = time.perf_counter()
        bm25_hits = await asyncio.to_thread(
            iterative_bm25_search,
            book,
            probe_q,
            5,
            2 if deep_search else 1,
        )
        bm25_ms = round((time.perf_counter() - t_bm0) * 1000, 2)

    evidence, enriched_refs = _merge_evidence_and_references(book, data, bm25_hits)
    return data, enriched_refs, bm25_hits, evidence, lightrag_ms, bm25_ms


def _build_meta(
    *,
    book: str,
    mode: QueryMode,
    deep_search: bool,
    rewrite_ms: float,
    lightrag_ms: float,
    bm25_ms: float,
    ttft_ms: float | None,
    total_ms: float,
    data: dict[str, Any],
    bm25_hits: list[dict[str, Any]],
    refused: bool,
    prompt_chars: int,
    answer_chars: int,
) -> dict[str, Any]:
    max_score = _extract_max_score(data)
    if max_score is None and bm25_hits:
        max_score = round(max(float(h.get("score", 0.0)) for h in bm25_hits), 4)
    return {
        "rewrite_ms": rewrite_ms,
        "lightrag_ms": lightrag_ms,
        "bm25_ms": bm25_ms,
        "ttft_ms": ttft_ms,
        "total_ms": total_ms,
        "hit_chunks": len(data.get("chunks") or []),
        "bm25_hits": len(bm25_hits),
        "max_score": max_score,
        "refused": refused,
        "prompt_chars": prompt_chars,
        "answer_chars": answer_chars,
        "book": book,
        "mode": mode,
        "deep_search": deep_search,
    }


async def ask(
    question: str,
    book: str,
    mode: QueryMode = "hybrid",
    stream: bool = False,
    history: list[dict] | None = None,
    decompose: bool = False,
    deep_search: bool = False,
) -> dict[str, Any]:
    """对指定书的图谱提问（单次检索 + 校准硬拒答 + 去重预算上下文 + 追踪元数据）。"""
    t_total0 = time.perf_counter()

    t_rw0 = time.perf_counter()
    probe_q, retrieve_q = await _prepare_question(question, history, decompose)
    rewrite_ms = round((time.perf_counter() - t_rw0) * 1000, 2)

    pool = await get_pool()
    rag = await pool.acquire(book)
    try:
        data, refs, bm25_hits, evidence, lightrag_ms, bm25_ms = await _retrieve_once(
            rag, book, probe_q, retrieve_q, mode, deep_search
        )
        if not _passes_refusal_guard(data, bm25_hits):
            meta = _build_meta(
                book=book,
                mode=mode,
                deep_search=deep_search,
                rewrite_ms=rewrite_ms,
                lightrag_ms=lightrag_ms,
                bm25_ms=bm25_ms,
                ttft_ms=None,
                total_ms=round((time.perf_counter() - t_total0) * 1000, 2),
                data=data,
                bm25_hits=bm25_hits,
                refused=True,
                prompt_chars=0,
                answer_chars=0,
            )
            _record_trace_safely(meta)
            return _hard_refuse(meta)

        sys_prompt, user_prompt = _build_synthesis_prompts(
            probe_q, data, bm25_hits, evidence=evidence
        )
        prompt_chars = len(sys_prompt) + len(user_prompt)
        llm_history = (
            []
            if (settings.enable_query_rewrite and probe_q != question)
            else (history or [])
        )

        query_llm = await _get_query_llm()
        t_gen0 = time.perf_counter()
        content = await query_llm(
            user_prompt,
            system_prompt=sys_prompt,
            history_messages=llm_history,
            stream=False,
        )
        ttft_ms = round((time.perf_counter() - t_gen0) * 1000, 2)
        content = (content or "").strip()
        if not content:
            meta = _build_meta(
                book=book,
                mode=mode,
                deep_search=deep_search,
                rewrite_ms=rewrite_ms,
                lightrag_ms=lightrag_ms,
                bm25_ms=bm25_ms,
                ttft_ms=ttft_ms,
                total_ms=round((time.perf_counter() - t_total0) * 1000, 2),
                data=data,
                bm25_hits=bm25_hits,
                refused=True,
                prompt_chars=prompt_chars,
                answer_chars=0,
            )
            _record_trace_safely(meta)
            return _hard_refuse(meta)

        meta = _build_meta(
            book=book,
            mode=mode,
            deep_search=deep_search,
            rewrite_ms=rewrite_ms,
            lightrag_ms=lightrag_ms,
            bm25_ms=bm25_ms,
            ttft_ms=ttft_ms,
            total_ms=round((time.perf_counter() - t_total0) * 1000, 2),
            data=data,
            bm25_hits=bm25_hits,
            refused=False,
            prompt_chars=prompt_chars,
            answer_chars=len(content),
        )
        _record_trace_safely(meta)
        return {"answer": content, "references": refs, "meta": meta}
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
    """流式问答生成器（单次检索 + 校准硬拒答 + 富引用 + 结束前 yield meta 事件）。"""
    t_total0 = time.perf_counter()

    t_rw0 = time.perf_counter()
    probe_q, retrieve_q = await _prepare_question(question, history, decompose)
    rewrite_ms = round((time.perf_counter() - t_rw0) * 1000, 2)

    pool = await get_pool()
    rag = await pool.acquire(book)
    try:
        data, refs, bm25_hits, evidence, lightrag_ms, bm25_ms = await _retrieve_once(
            rag, book, probe_q, retrieve_q, mode, deep_search
        )
        if not _passes_refusal_guard(data, bm25_hits):
            yield {"type": "refuse", "content": settings.hard_refuse_answer}
            meta = _build_meta(
                book=book,
                mode=mode,
                deep_search=deep_search,
                rewrite_ms=rewrite_ms,
                lightrag_ms=lightrag_ms,
                bm25_ms=bm25_ms,
                ttft_ms=None,
                total_ms=round((time.perf_counter() - t_total0) * 1000, 2),
                data=data,
                bm25_hits=bm25_hits,
                refused=True,
                prompt_chars=0,
                answer_chars=0,
            )
            _record_trace_safely(meta)
            yield {"type": "meta", "content": meta}
            return

        if refs:
            yield {"type": "references", "content": refs}

        sys_prompt, user_prompt = _build_synthesis_prompts(
            probe_q, data, bm25_hits, evidence=evidence
        )
        prompt_chars = len(sys_prompt) + len(user_prompt)
        llm_history = (
            []
            if (settings.enable_query_rewrite and probe_q != question)
            else (history or [])
        )

        query_llm = await _get_query_llm()
        t_gen0 = time.perf_counter()
        ttft_ms: float | None = None
        answer_chars = 0
        refused = False

        resp = await query_llm(
            user_prompt,
            system_prompt=sys_prompt,
            history_messages=llm_history,
            stream=True,
        )
        if inspect.isasyncgen(resp) or hasattr(resp, "__aiter__"):
            emitted = False
            async for chunk in resp:
                if chunk:
                    if not emitted:
                        ttft_ms = round((time.perf_counter() - t_gen0) * 1000, 2)
                        emitted = True
                    answer_chars += len(chunk)
                    yield {"type": "token", "content": chunk}
            if not emitted:
                refused = True
                yield {"type": "refuse", "content": settings.hard_refuse_answer}
        else:
            text = str(resp or "").strip()
            if text:
                ttft_ms = round((time.perf_counter() - t_gen0) * 1000, 2)
                answer_chars = len(text)
                yield {"type": "token", "content": text}
            else:
                refused = True
                yield {"type": "refuse", "content": settings.hard_refuse_answer}

        meta = _build_meta(
            book=book,
            mode=mode,
            deep_search=deep_search,
            rewrite_ms=rewrite_ms,
            lightrag_ms=lightrag_ms,
            bm25_ms=bm25_ms,
            ttft_ms=ttft_ms,
            total_ms=round((time.perf_counter() - t_total0) * 1000, 2),
            data=data,
            bm25_hits=bm25_hits,
            refused=refused,
            prompt_chars=prompt_chars,
            answer_chars=answer_chars,
        )
        _record_trace_safely(meta)
        yield {"type": "meta", "content": meta}
    finally:
        await pool.release(book)


# ---------- Neo4j Cypher & 统计（异步复用池 + 同步 CLI 兼容）----------

async def cypher_query_async(cypher: str, book: str | None = None) -> list[dict]:
    """异步执行只读 Cypher（复用全局 AsyncGraphDatabase.driver，强制 READ 事务）。"""
    return await run_read_cypher(cypher)


def cypher_query(cypher: str, book: str | None = None) -> list[dict]:
    """同步只读 Cypher（供 CLI 兼容调用，同样强制 READ 事务）。"""
    return run_read_cypher_sync(cypher)


def _networkx_graph_stats(book: str | None = None) -> dict:
    """从本地 NetworkX GraphML 文件统计节点与关系数量（零容器模式，不触碰 Bolt）。"""
    import networkx as nx

    def _count_file(graphml_path: Path) -> tuple[int, int]:
        if not graphml_path.exists() or not graphml_path.is_file():
            return 0, 0
        try:
            g = nx.read_graphml(graphml_path)
            return g.number_of_nodes(), g.number_of_edges()
        except Exception as e:
            logger.warning("读取 GraphML 统计失败 (%s): %r", graphml_path, e)
            return 0, 0

    if book:
        nodes, rels = _count_file(
            settings.working_dir / book / "graph_chunk_entity_relation.graphml"
        )
        return {
            "node_counts_by_label": {book: nodes},
            "total_nodes": nodes,
            "total_relationships": rels,
        }

    node_counts: dict[str, int] = {}
    total_rels = 0
    if settings.working_dir.exists():
        for sub in sorted(settings.working_dir.iterdir()):
            if not sub.is_dir():
                continue
            gpath = sub / "graph_chunk_entity_relation.graphml"
            if not gpath.exists():
                continue
            n_cnt, e_cnt = _count_file(gpath)
            node_counts[sub.name] = n_cnt
            total_rels += e_cnt

    return {
        "node_counts_by_label": node_counts,
        "total_nodes": sum(node_counts.values()),
        "total_relationships": total_rels,
    }


async def graph_stats_async(book: str | None = None) -> dict:
    """异步查看图谱统计（自动适配 NetworkXStorage 本地 GraphML 与 Bolt 图库）。"""
    if settings.graph_storage == "NetworkXStorage":
        return await asyncio.to_thread(_networkx_graph_stats, book)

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
    """同步图谱统计（供 CLI 兼容调用，自动适配 NetworkXStorage 与 Bolt 图库）。"""
    if settings.graph_storage == "NetworkXStorage":
        return _networkx_graph_stats(book)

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
