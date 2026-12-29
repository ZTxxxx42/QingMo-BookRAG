"""SAG 启发式本地 BM25 全文索引与多轮证据追查（基于 SQLite FTS5，零外部依赖）。

核心思想借鉴 SAG2：
- 建库阶段零 LLM / 零 Embedding 成本，毫秒级为每本书原文分块建立 FTS5 BM25 倒排索引；
- 中英文混合分词（英文按词、中文按二元切词 + 单字兜底），无需额外分词库即可精确召回专有名词、人名、术语；
- 支持单轮 BM25 精确补强与多轮迭代追查（伪相关反馈：从首轮高分证据段落提取新关键词展开第二轮检索）。
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

from config import settings

logger = logging.getLogger("book_kg.bm25")

_EN_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}")
_ZH_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

_STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "have", "were", "what",
    "when", "where", "which", "who", "how", "why", "are", "was", "not", "but",
    "about", "into", "their", "there", "they", "been", "will", "would", "could",
    "什么", "怎么", "为什么", "哪些", "如何", "是否", "可以", "这个", "那个", "以及",
    "因为", "所以", "但是", "如果", "一个", "他们", "她们", "它们", "我们", "你们",
    "自己", "没有", "已经", "通过", "进行", "主要", "关于", "书中", "请问", "一下",
}


def tokenize_for_fts(text: str) -> str:
    """将中英文文本转为适合 SQLite FTS5 索引/查询的空格分隔词项串。

    - 英文/数字：保留小写词元；
    - 中文连续片段：生成相邻 2-gram（长度 >= 2），若长度为 1 则保留单字。
    """
    if not text:
        return ""
    tokens: list[str] = []
    for m in _EN_TOKEN_RE.finditer(text):
        tok = m.group(0).lower()
        if tok not in _STOPWORDS:
            tokens.append(tok)
    for m in _ZH_RUN_RE.finditer(text):
        run = m.group(0)
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                if bg not in _STOPWORDS:
                    tokens.append(bg)
    return " ".join(tokens)


def _bm25_db_path(book: str) -> Path:
    return settings.working_dir / book / "bm25.db"


def _open_bm25_conn(db_file: Path) -> sqlite3.Connection:
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_file), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts
        USING fts5(chunk_id UNINDEXED, raw_text UNINDEXED, tokens, tokenize='unicode61')
        """
    )
    return conn


def index_book_chunks(book: str, chunks: list[str]) -> int:
    """为指定书重建本地 BM25 FTS5 索引，返回入库块数。"""
    db_file = _bm25_db_path(book)
    conn = _open_bm25_conn(db_file)
    try:
        conn.execute("DELETE FROM chunks_fts")
        rows = [
            (f"bm25-{idx}", text, tokenize_for_fts(text))
            for idx, text in enumerate(chunks)
            if text and text.strip()
        ]
        conn.executemany(
            "INSERT INTO chunks_fts (chunk_id, raw_text, tokens) VALUES (?, ?, ?)",
            rows,
        )
        conn.commit()
        logger.info("BM25 索引构建完成: book=%s chunks=%d", book, len(rows))
        return len(rows)
    finally:
        conn.close()


def ensure_index_from_kv(book: str) -> bool:
    """若书的 bm25.db 尚未建立，尝试从 LightRAG KV ``kv_store_text_chunks.json`` 自动回填。"""
    db_file = _bm25_db_path(book)
    if db_file.exists():
        return True
    kv_chunks = settings.working_dir / book / "kv_store_text_chunks.json"
    if not kv_chunks.exists():
        return False
    try:
        data = json.loads(kv_chunks.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data:
            return False
        texts = [
            str(v.get("content", "")).strip()
            for v in data.values()
            if isinstance(v, dict) and str(v.get("content", "")).strip()
        ]
        if not texts:
            return False
        index_book_chunks(book, texts)
        return True
    except Exception as e:
        logger.warning("从 KV 回填 BM25 索引失败 (book=%s): %r", book, e)
        return False


def _build_fts_or_query(query: str, max_terms: int = 24) -> str:
    tokens = tokenize_for_fts(query).split()
    # 去重保序
    uniq: list[str] = []
    seen: set[str] = set()
    for t in tokens:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
        if len(uniq) >= max_terms:
            break
    if not uniq:
        return ""
    return " OR ".join(f'"{t}"' for t in uniq)


def search_bm25(book: str, query: str, top_k: int = 5) -> list[dict[str, Any]]:
    """单轮本地 BM25 检索，返回按相关度降序的证据段落列表。"""
    if not ensure_index_from_kv(book):
        return []
    fts_q = _build_fts_or_query(query)
    if not fts_q:
        return []
    db_file = _bm25_db_path(book)
    conn = _open_bm25_conn(db_file)
    try:
        rows = conn.execute(
            """
            SELECT chunk_id, raw_text, bm25(chunks_fts) AS rank
              FROM chunks_fts
             WHERE chunks_fts MATCH ?
             ORDER BY rank ASC
             LIMIT ?
            """,
            (fts_q, top_k),
        ).fetchall()
        # SQLite FTS5 bm25() 越小（越负）越相关，转为正分便于理解与比较
        out: list[dict[str, Any]] = []
        for r in rows:
            raw_rank = float(r["rank"])
            score = round(1.0 / (1.0 + max(0.0, raw_rank + 10.0) / 10.0), 4) if raw_rank < 0 else round(1.0 / (1.0 + raw_rank), 4)
            out.append({
                "chunk_id": r["chunk_id"],
                "content": r["raw_text"],
                "score": score,
                "file_path": book,
                "source": "bm25",
            })
        return out
    except Exception as e:
        logger.warning("BM25 检索失败 (book=%s): %r", book, e)
        return []
    finally:
        conn.close()


def extract_followup_terms(
    query: str,
    evidence_chunks: list[dict[str, Any]],
    max_terms: int = 24,
) -> list[str]:
    """伪相关反馈（SAG2 启发）：从首轮高分证据段落中提取查询未出现的高频显著词项（确定性保序）。"""
    q_tokens = set(tokenize_for_fts(query).split())
    counter: Counter[str] = Counter()
    for ch in evidence_chunks[:3]:
        # dict.fromkeys 去重且保持原文出现顺序，避免 set 随机哈希导致二跳不稳定
        toks = dict.fromkeys(tokenize_for_fts(ch.get("content", "")).split())
        for t in toks:
            if t not in q_tokens and t not in _STOPWORDS and len(t) >= 2:
                counter[t] += 1
    # 按频次降序、词长降序、首次出现顺序稳定排序
    ranked = sorted(counter.items(), key=lambda kv: (-kv[1], -len(kv[0])))
    return [term for term, _ in ranked[:max_terms]]


def iterative_bm25_search(
    book: str,
    query: str,
    top_k: int = 5,
    max_hops: int = 2,
) -> list[dict[str, Any]]:
    """多轮 BM25 证据追查循环：首轮检索 → 从高分段落挑词 → 二跳补充关联证据。"""
    seen_ids: set[str] = set()
    collected: list[dict[str, Any]] = []

    hop1 = search_bm25(book, query, top_k=top_k)
    for item in hop1:
        seen_ids.add(item["chunk_id"])
        collected.append(item)

    if max_hops <= 1 or not hop1:
        return collected[:top_k]

    followup_terms = extract_followup_terms(query, hop1, max_terms=24)
    if not followup_terms:
        return collected[:top_k]

    hop2_query = " ".join(followup_terms)
    hop2 = search_bm25(book, hop2_query, top_k=top_k)
    for item in hop2:
        if item["chunk_id"] not in seen_ids:
            item["hop"] = 2
            seen_ids.add(item["chunk_id"])
            collected.append(item)

    return collected[: max(top_k, top_k + 2)]
