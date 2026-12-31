"""SAG 启发式本地 BM25 全文索引与多轮证据追查（基于 SQLite FTS5，零外部依赖）。

核心思想借鉴 SAG2：
- 建库阶段零 LLM / 零 Embedding 成本，毫秒级为每本书原文分块建立 FTS5 BM25 倒排索引（含章节/页码元数据）；
- 中英文混合分词（英文按词、中文按二元切词 + 单字兜底），无需额外分词库即可精确召回专有名词、人名、术语；
- 支持校准后的 BM25 相关性评分（结合 BM25 强度与查询词项覆盖率），以及单轮精确补强与多轮伪相关反馈追查。
"""
from __future__ import annotations

import json
import logging
import math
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

_FTS_CREATE_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts
USING fts5(chunk_id UNINDEXED, raw_text UNINDEXED, chapter UNINDEXED, page UNINDEXED, tokens, tokenize='unicode61')
"""
_EXPECTED_COLS = {"chunk_id", "raw_text", "chapter", "page", "tokens"}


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


def _ensure_fts_schema(conn: sqlite3.Connection) -> None:
    """确保 chunks_fts 具备 5 列新 schema；若为旧 3 列 schema 则无损迁移重建。"""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_fts'"
    ).fetchone()
    if not exists:
        conn.execute(_FTS_CREATE_SQL)
        return

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(chunks_fts)").fetchall()}
    if _EXPECTED_COLS.issubset(cols):
        return

    # 兼容旧 3 列 schema (chunk_id, raw_text, tokens)：读出旧数据后重建并回填
    legacy_rows: list[tuple[str, str, str, str, str]] = []
    if {"chunk_id", "raw_text", "tokens"}.issubset(cols):
        try:
            for r in conn.execute("SELECT chunk_id, raw_text, tokens FROM chunks_fts").fetchall():
                legacy_rows.append((r["chunk_id"], r["raw_text"], "", "", r["tokens"]))
        except Exception as e:
            logger.warning("读取旧 BM25 表失败，将直接重建空表: %r", e)

    conn.execute("DROP TABLE IF EXISTS chunks_fts")
    conn.execute(_FTS_CREATE_SQL)
    if legacy_rows:
        conn.executemany(
            "INSERT INTO chunks_fts (chunk_id, raw_text, chapter, page, tokens) VALUES (?, ?, ?, ?, ?)",
            legacy_rows,
        )
    conn.commit()
    logger.info("BM25 FTS5 表结构已自动升级至 5 列 schema（迁移 %d 条记录）", len(legacy_rows))


def _open_bm25_conn(db_file: Path) -> sqlite3.Connection:
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_file), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    _ensure_fts_schema(conn)
    return conn


def index_book_chunks(book: str, chunks: list[str] | list[dict[str, Any]]) -> int:
    """为指定书重建本地 BM25 FTS5 索引，返回入库块数。

    兼容 ``list[str]``（纯文本块）与 ``list[dict]``（含 ``content``/``chapter``/``page``/``chunk_id``）。
    """
    db_file = _bm25_db_path(book)
    conn = _open_bm25_conn(db_file)
    try:
        conn.execute("DELETE FROM chunks_fts")
        rows: list[tuple[str, str, str, str, str]] = []
        for idx, item in enumerate(chunks):
            if isinstance(item, dict):
                text = str(item.get("content") or item.get("text") or "").strip()
                chunk_id = str(item.get("chunk_id") or f"bm25-{idx}")
                chapter = str(item.get("chapter") or "").strip()
                raw_page = item.get("page")
                page_str = "" if raw_page is None else str(raw_page)
            else:
                text = str(item or "").strip()
                chunk_id = f"bm25-{idx}"
                chapter = ""
                page_str = ""
            if not text:
                continue
            rows.append((chunk_id, text, chapter, page_str, tokenize_for_fts(text)))

        conn.executemany(
            "INSERT INTO chunks_fts (chunk_id, raw_text, chapter, page, tokens) VALUES (?, ?, ?, ?, ?)",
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


def _unique_query_terms(query: str, max_terms: int = 24) -> list[str]:
    tokens = tokenize_for_fts(query).split()
    uniq: list[str] = []
    seen: set[str] = set()
    for t in tokens:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
        if len(uniq) >= max_terms:
            break
    return uniq


def _build_fts_or_query(query: str, max_terms: int = 24) -> str:
    uniq = _unique_query_terms(query, max_terms=max_terms)
    if not uniq:
        return ""
    return " OR ".join(f'"{t}"' for t in uniq)


def _parse_page(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _calibrate_bm25_score(
    raw_rank: float,
    term_coverage: float,
    total_docs: int,
) -> float:
    """将 SQLite FTS5 bm25() 原始负值与词项覆盖率融合为 [0, 1) 校准分。

    标准公式：
        bm25_strength = 1.0 - exp(-abs(min(0.0, raw_rank)) / 8.0)
        score = bm25_strength * (0.35 + 0.65 * term_coverage)

    对极小语料（<=4 块）或全部命中词项均触发 FTS5 IDF 截断（df >= N/2 导致
    raw_rank ≈ -1e-6）的退化边界，用词项覆盖率保底避免合法强命中被误判为 0。
    """
    bm25_strength = 1.0 - math.exp(-abs(min(0.0, raw_rank)) / 8.0)
    if total_docs <= 4 and abs(raw_rank) < 0.5:
        bm25_strength = max(bm25_strength, 0.9 * term_coverage)
    elif abs(raw_rank) < 1e-4 and term_coverage >= 0.5:
        bm25_strength = max(bm25_strength, 0.6 * term_coverage)
    return round(bm25_strength * (0.35 + 0.65 * term_coverage), 4)


def search_bm25(book: str, query: str, top_k: int = 5) -> list[dict[str, Any]]:
    """单轮本地 BM25 检索，返回按校准相关度降序的证据段落列表。"""
    if not ensure_index_from_kv(book):
        return []
    uniq_terms = _unique_query_terms(query)
    if not uniq_terms:
        return []
    fts_q = " OR ".join(f'"{t}"' for t in uniq_terms)
    query_terms_set = set(uniq_terms)
    total_unique_terms = len(query_terms_set)

    db_file = _bm25_db_path(book)
    conn = _open_bm25_conn(db_file)
    try:
        total_docs_row = conn.execute("SELECT COUNT(*) AS cnt FROM chunks_fts").fetchone()
        total_docs = int(total_docs_row["cnt"]) if total_docs_row else 0
        rows = conn.execute(
            """
            SELECT chunk_id, raw_text, chapter, page, tokens, bm25(chunks_fts) AS rank
              FROM chunks_fts
             WHERE chunks_fts MATCH ?
             ORDER BY rank ASC
             LIMIT ?
            """,
            (fts_q, top_k),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            raw_rank = float(r["rank"])
            doc_terms = set((r["tokens"] or "").split())
            matched = len(query_terms_set & doc_terms)
            term_coverage = round(matched / total_unique_terms, 4) if total_unique_terms else 0.0
            score = _calibrate_bm25_score(raw_rank, term_coverage, total_docs)
            chapter_val = (r["chapter"] or "").strip() or None
            out.append({
                "chunk_id": r["chunk_id"],
                "content": r["raw_text"],
                "chapter": chapter_val,
                "page": _parse_page(r["page"]),
                "term_coverage": term_coverage,
                "raw_bm25": round(raw_rank, 4),
                "score": score,
                "file_path": book,
                "source": "bm25",
            })
        out.sort(key=lambda x: (-x["score"], x["raw_bm25"]))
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
        item.setdefault("hop", 1)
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
