"""QingMo-BookRAG 自动化评测脚本（支持离线零成本 BM25/拒答评测 & 在线端到端问答评测）。

用法示例：
  # 离线模式（默认，零 LLM/Embedding API 消耗，构建临时 BM25 索引）
  python eval/run_eval.py --mode offline

  # 离线模式 + 导出 JSON 报告 + 严格阈值门禁
  python eval/run_eval.py --mode offline --json-out eval/report_offline.json --strict

  # 在线模式（需先将 eval/sample_book.md 入库到目标 workspace）
  python eval/run_eval.py --mode online --book sample_book.md --query-mode hybrid
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

# 确保从任意工作目录运行都能导入仓库根目录的 config / src
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from config import settings
from src import bm25_index, loader
from src.query import _passes_refusal_guard

DEFAULT_BOOK_FILE = REPO_ROOT / "eval" / "sample_book.md"
DEFAULT_DATASET_FILE = REPO_ROOT / "eval" / "dataset.json"

# --strict 模式默认门禁阈值
OFFLINE_THRESHOLDS = {
    "recall_at_k_2hop": 0.80,
    "mrr_2hop": 0.75,
    "chapter_hit_rate_2hop": 0.80,
    "oos_refusal_accuracy": 0.80,
    "false_refusal_rate": 0.15,
}

ONLINE_THRESHOLDS = {
    "keyword_recall": 0.70,
    "oos_refusal_accuracy": 0.80,
    "false_refusal_rate": 0.20,
    "citation_rate": 0.80,
}


def _configure_stdout() -> None:
    """避免 Windows GBK 控制台打印中文/表格字符时报错。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _load_dataset(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"评测数据集格式无效或为空：{path}")
    return raw


def _chunk_book(
    book_file: Path,
    chunk_size: int,
    chunk_overlap: int,
) -> tuple[list[dict[str, Any]], str]:
    """优先使用 v1.1 章节感知切块接口，兼容回退到旧版 load_book/split_into_chunks。"""
    if hasattr(loader, "load_book_sections") and hasattr(loader, "split_sections_into_chunks"):
        sections = loader.load_book_sections(book_file)
        chunks = loader.split_sections_into_chunks(
            sections,
            chunk_size=chunk_size,
            overlap=chunk_overlap,
        )
        normalized: list[dict[str, Any]] = []
        for idx, ch in enumerate(chunks):
            if isinstance(ch, dict):
                normalized.append({
                    "chunk_id": ch.get("chunk_id") or f"bm25-{idx}",
                    "content": str(ch.get("content") or ch.get("text") or ""),
                    "chapter": str(ch.get("chapter") or ""),
                    "page": ch.get("page"),
                    "order": ch.get("order", idx),
                })
            else:
                normalized.append({
                    "chunk_id": f"bm25-{idx}",
                    "content": str(ch),
                    "chapter": "",
                    "page": None,
                    "order": idx,
                })
        return normalized, "section_aware"

    # 兼容回退：手动按 `# ` 标题切分章节并复用 split_into_chunks
    full_text = loader.load_book(book_file)
    sections: list[tuple[str, str]] = []
    cur_chapter = ""
    cur_lines: list[str] = []
    for line in full_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            if cur_lines:
                sections.append((cur_chapter, "\n".join(cur_lines).strip()))
                cur_lines = []
            cur_chapter = stripped.lstrip("#").strip()
        else:
            cur_lines.append(line)
    if cur_lines:
        sections.append((cur_chapter, "\n".join(cur_lines).strip()))

    normalized = []
    idx = 0
    for chap, body in sections:
        if not body:
            continue
        for part in loader.split_into_chunks(body, chunk_size=chunk_size, overlap=chunk_overlap):
            normalized.append({
                "chunk_id": f"bm25-{idx}",
                "content": part,
                "chapter": chap,
                "page": None,
                "order": idx,
            })
            idx += 1
    return normalized, "legacy_fallback"


def _index_chunks_compat(book_id: str, chunk_dicts: list[dict[str, Any]]) -> tuple[int, bool]:
    """调用 bm25_index.index_book_chunks，兼容新版 dict 列表与旧版 str 列表。"""
    try:
        count = bm25_index.index_book_chunks(book_id, chunk_dicts)  # type: ignore[arg-type]
        return count, True
    except (TypeError, AttributeError):
        count = bm25_index.index_book_chunks(book_id, [c["content"] for c in chunk_dicts])
        return count, False


def _norm(text: str) -> str:
    return (text or "").lower()


def _keyword_match_ratio(text: str, expected_keywords: list[str]) -> float:
    if not expected_keywords:
        return 1.0
    hay = _norm(text)
    matched = sum(1 for kw in expected_keywords if _norm(kw) in hay)
    return matched / len(expected_keywords)


def _compute_mrr(hits: list[dict[str, Any]], expected_keywords: list[str]) -> float:
    if not expected_keywords:
        return 1.0
    kws = [_norm(k) for k in expected_keywords]
    for rank, hit in enumerate(hits, start=1):
        content = _norm(str(hit.get("content", "")))
        if any(kw in content for kw in kws):
            return 1.0 / rank
    return 0.0


def _chapter_hit_ratio(
    hits: list[dict[str, Any]],
    expected_chapters: list[str],
    chunk_chapter_map: dict[str, str],
) -> float:
    if not expected_chapters:
        return 1.0
    hit_chapters: list[str] = []
    for h in hits:
        chap = str(h.get("chapter") or "").strip()
        if not chap:
            chap = chunk_chapter_map.get(str(h.get("chunk_id", "")), "")
        if chap:
            hit_chapters.append(_norm(chap))
    if not hit_chapters:
        return 0.0
    matched = 0
    for exp in expected_chapters:
        exp_n = _norm(exp)
        # 允许精确匹配或核心章号前缀匹配（例如 "第一章" 包含于 "第一章 寒山奠基与星图遗卷"）
        if any(exp_n in hc or hc in exp_n for hc in hit_chapters):
            matched += 1
    return matched / len(expected_chapters)


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = (len(s) - 1) * (p / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


def run_offline_eval(
    book_file: Path,
    dataset: list[dict[str, Any]],
    chunk_size: int = 480,
    chunk_overlap: int = 60,
    top_k: int = 5,
) -> dict[str, Any]:
    """离线零成本评测：构建临时 BM25 索引，对比 1-hop vs 2-hop 与拒答护栏准确率。"""
    t0 = time.perf_counter()
    chunk_dicts, loader_mode = _chunk_book(book_file, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    chunk_chapter_map = {c["chunk_id"]: c["chapter"] for c in chunk_dicts}

    orig_working_dir = settings.working_dir
    book_id = f"eval_{book_file.stem}"

    cases_out: list[dict[str, Any]] = []
    by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)

    with tempfile.TemporaryDirectory(prefix="qingmo_eval_") as tmpdir:
        settings.working_dir = Path(tmpdir)
        try:
            indexed_count, structured_bm25 = _index_chunks_compat(book_id, chunk_dicts)

            for item in dataset:
                qid = item["id"]
                cat = item["category"]
                question = item["question"]
                exp_kws = list(item.get("expected_keywords") or [])
                exp_chaps = list(item.get("expected_chapters") or [])
                should_refuse = bool(item.get("should_refuse", False))

                hop1 = bm25_index.search_bm25(book_id, question, top_k=top_k)
                hop2 = bm25_index.iterative_bm25_search(book_id, question, top_k=top_k, max_hops=2)

                # 拒答护栏评估：以空 LightRAG 结果 + 首轮 BM25 命中模拟无图谱直出场景
                guard_passed = _passes_refusal_guard({}, hop1)
                refused = not guard_passed

                top1_score = float(hop1[0].get("score", 0.0)) if hop1 else 0.0
                top1_cov = hop1[0].get("term_coverage") if hop1 else 0.0

                if should_refuse:
                    rec = {
                        "id": qid,
                        "category": cat,
                        "should_refuse": True,
                        "refused": refused,
                        "correct_refusal": refused,
                        "top1_score": round(top1_score, 4),
                        "top1_term_coverage": round(float(top1_cov), 4) if top1_cov is not None else None,
                        "hop1_hits": len(hop1),
                    }
                else:
                    hop1_text = "\n".join(str(h.get("content", "")) for h in hop1[:top_k])
                    hop2_text = "\n".join(str(h.get("content", "")) for h in hop2)

                    r1 = _keyword_match_ratio(hop1_text, exp_kws)
                    r2 = _keyword_match_ratio(hop2_text, exp_kws)
                    mrr1 = _compute_mrr(hop1[:top_k], exp_kws)
                    mrr2 = _compute_mrr(hop2, exp_kws)
                    ch1 = _chapter_hit_ratio(hop1[:top_k], exp_chaps, chunk_chapter_map)
                    ch2 = _chapter_hit_ratio(hop2, exp_chaps, chunk_chapter_map)

                    rec = {
                        "id": qid,
                        "category": cat,
                        "should_refuse": False,
                        "recall_1hop": round(r1, 4),
                        "recall_2hop": round(r2, 4),
                        "mrr_1hop": round(mrr1, 4),
                        "mrr_2hop": round(mrr2, 4),
                        "chapter_hit_1hop": round(ch1, 4),
                        "chapter_hit_2hop": round(ch2, 4),
                        "false_refusal": refused,
                        "top1_score": round(top1_score, 4),
                        "top1_term_coverage": round(float(top1_cov), 4) if top1_cov is not None else None,
                    }

                cases_out.append(rec)
                by_cat[cat].append(rec)
        finally:
            settings.working_dir = orig_working_dir

    in_scope = [c for c in cases_out if not c["should_refuse"]]
    oos = [c for c in cases_out if c["should_refuse"]]

    def _avg(rows: list[dict[str, Any]], key: str) -> float:
        if not rows:
            return 0.0
        return round(sum(float(r[key]) for r in rows) / len(rows), 4)

    summary = {
        "total_cases": len(cases_out),
        "in_scope_cases": len(in_scope),
        "out_of_scope_cases": len(oos),
        "indexed_chunks": indexed_count,
        "loader_mode": loader_mode,
        "structured_bm25": structured_bm25,
        "top_k": top_k,
        "recall_at_k_1hop": _avg(in_scope, "recall_1hop"),
        "recall_at_k_2hop": _avg(in_scope, "recall_2hop"),
        "mrr_1hop": _avg(in_scope, "mrr_1hop"),
        "mrr_2hop": _avg(in_scope, "mrr_2hop"),
        "chapter_hit_rate_1hop": _avg(in_scope, "chapter_hit_1hop"),
        "chapter_hit_rate_2hop": _avg(in_scope, "chapter_hit_2hop"),
        "oos_refusal_accuracy": round(
            sum(1 for c in oos if c["correct_refusal"]) / len(oos), 4
        ) if oos else 1.0,
        "false_refusal_rate": round(
            sum(1 for c in in_scope if c["false_refusal"]) / len(in_scope), 4
        ) if in_scope else 0.0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }

    category_summary: dict[str, dict[str, Any]] = {}
    for cat, rows in by_cat.items():
        if rows[0]["should_refuse"]:
            category_summary[cat] = {
                "count": len(rows),
                "refusal_accuracy": round(
                    sum(1 for r in rows if r["correct_refusal"]) / len(rows), 4
                ),
            }
        else:
            category_summary[cat] = {
                "count": len(rows),
                "recall_1hop": _avg(rows, "recall_1hop"),
                "recall_2hop": _avg(rows, "recall_2hop"),
                "mrr_1hop": _avg(rows, "mrr_1hop"),
                "mrr_2hop": _avg(rows, "mrr_2hop"),
                "chapter_hit_1hop": _avg(rows, "chapter_hit_1hop"),
                "chapter_hit_2hop": _avg(rows, "chapter_hit_2hop"),
                "false_refusal_rate": round(
                    sum(1 for r in rows if r["false_refusal"]) / len(rows), 4
                ),
            }

    return {
        "mode": "offline",
        "book_file": str(book_file),
        "dataset_file": str(DEFAULT_DATASET_FILE),
        "summary": summary,
        "by_category": category_summary,
        "cases": cases_out,
    }


def _is_refusal_response(resp: dict[str, Any]) -> bool:
    meta = resp.get("meta")
    if isinstance(meta, dict) and meta.get("refused") is True:
        return True
    answer = str(resp.get("answer") or "").strip()
    if answer == settings.hard_refuse_answer.strip():
        return True
    refs = resp.get("references") or []
    if not refs and any(
        phrase in answer
        for phrase in ("未找到足够信息", "未提及", "没有提及", "无法回答", "知识库中未找到")
    ):
        return True
    return False


async def run_online_eval(
    book: str,
    dataset: list[dict[str, Any]],
    query_mode: str = "hybrid",
    deep_search: bool = False,
) -> dict[str, Any]:
    """在线端到端评测：调用 src.query.ask 衡量关键词召回、拒答准确率、引用率与延迟。"""
    from src.query import ask

    t0 = time.perf_counter()
    cases_out: list[dict[str, Any]] = []
    by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    latencies_ms: list[float] = []

    for item in dataset:
        qid = item["id"]
        cat = item["category"]
        question = item["question"]
        exp_kws = list(item.get("expected_keywords") or [])
        should_refuse = bool(item.get("should_refuse", False))

        qs = time.perf_counter()
        resp = await ask(
            question=question,
            book=book,
            mode=query_mode,  # type: ignore[arg-type]
            deep_search=deep_search,
        )
        wall_ms = round((time.perf_counter() - qs) * 1000, 1)
        latencies_ms.append(wall_ms)

        answer = str(resp.get("answer") or "")
        refs = resp.get("references") or []
        refused = _is_refusal_response(resp)
        has_citation = len(refs) > 0

        if should_refuse:
            rec = {
                "id": qid,
                "category": cat,
                "should_refuse": True,
                "refused": refused,
                "correct_refusal": refused,
                "latency_ms": wall_ms,
                "ref_count": len(refs),
            }
        else:
            kw_rec = _keyword_match_ratio(answer, exp_kws)
            rec = {
                "id": qid,
                "category": cat,
                "should_refuse": False,
                "keyword_recall": round(kw_rec, 4),
                "false_refusal": refused,
                "has_citation": has_citation,
                "latency_ms": wall_ms,
                "ref_count": len(refs),
            }

        cases_out.append(rec)
        by_cat[cat].append(rec)

    in_scope = [c for c in cases_out if not c["should_refuse"]]
    oos = [c for c in cases_out if c["should_refuse"]]
    non_refused_in_scope = [c for c in in_scope if not c["false_refusal"]]

    summary = {
        "total_cases": len(cases_out),
        "in_scope_cases": len(in_scope),
        "out_of_scope_cases": len(oos),
        "book": book,
        "query_mode": query_mode,
        "deep_search": deep_search,
        "keyword_recall": round(
            sum(c["keyword_recall"] for c in in_scope) / len(in_scope), 4
        ) if in_scope else 0.0,
        "oos_refusal_accuracy": round(
            sum(1 for c in oos if c["correct_refusal"]) / len(oos), 4
        ) if oos else 1.0,
        "false_refusal_rate": round(
            sum(1 for c in in_scope if c["false_refusal"]) / len(in_scope), 4
        ) if in_scope else 0.0,
        "citation_rate": round(
            sum(1 for c in non_refused_in_scope if c["has_citation"]) / len(non_refused_in_scope), 4
        ) if non_refused_in_scope else 0.0,
        "latency_p50_ms": round(_percentile(latencies_ms, 50), 1),
        "latency_p95_ms": round(_percentile(latencies_ms, 95), 1),
        "latency_mean_ms": round(statistics.mean(latencies_ms), 1) if latencies_ms else 0.0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }

    category_summary: dict[str, dict[str, Any]] = {}
    for cat, rows in by_cat.items():
        if rows[0]["should_refuse"]:
            category_summary[cat] = {
                "count": len(rows),
                "refusal_accuracy": round(
                    sum(1 for r in rows if r["correct_refusal"]) / len(rows), 4
                ),
            }
        else:
            category_summary[cat] = {
                "count": len(rows),
                "keyword_recall": round(
                    sum(r["keyword_recall"] for r in rows) / len(rows), 4
                ),
                "citation_rate": round(
                    sum(1 for r in rows if r["has_citation"]) / len(rows), 4
                ),
                "false_refusal_rate": round(
                    sum(1 for r in rows if r["false_refusal"]) / len(rows), 4
                ),
            }

    return {
        "mode": "online",
        "book": book,
        "summary": summary,
        "by_category": category_summary,
        "cases": cases_out,
    }


def _pct(val: float) -> str:
    return f"{val * 100:6.2f}%"


def print_offline_report(report: dict[str, Any]) -> None:
    s = report["summary"]
    print("=" * 78)
    print("QingMo-BookRAG 评测报告 [OFFLINE BM25 + 拒答护栏]")
    print("=" * 78)
    print(
        f"样本总数: {s['total_cases']} (书内 {s['in_scope_cases']} / 越界 {s['out_of_scope_cases']}) | "
        f"索引分块: {s['indexed_chunks']} | 切块模式: {s['loader_mode']} | "
        f"耗时: {s['elapsed_ms']} ms"
    )
    print("-" * 78)
    print(f"{'指标':<28} {'BM25 1-Hop':>14} {'BM25 2-Hop':>14} {'Delta':>14}")
    print("-" * 78)
    k = s["top_k"]
    rows = [
        (f"Recall@{k}", s["recall_at_k_1hop"], s["recall_at_k_2hop"]),
        (f"MRR@{k}", s["mrr_1hop"], s["mrr_2hop"]),
        ("Chapter Hit Rate", s["chapter_hit_rate_1hop"], s["chapter_hit_rate_2hop"]),
    ]
    for label, v1, v2 in rows:
        delta = v2 - v1
        sign = "+" if delta >= 0 else ""
        print(f"{label:<28} {_pct(v1):>14} {_pct(v2):>14} {f'{sign}{delta*100:.2f}%':>14}")
    print("-" * 78)
    print(f"{'Out-of-Scope Refusal Acc':<28} {_pct(s['oos_refusal_accuracy']):>14}")
    print(f"{'In-Scope False-Refusal Rate':<28} {_pct(s['false_refusal_rate']):>14}")
    print("-" * 78)
    print(f"{'分类':<16} {'用例':>4} {'R@K(1h)':>10} {'R@K(2h)':>10} {'MRR(2h)':>10} {'Chap(2h)':>10} {'拒答/误拒':>10}")
    print("-" * 78)
    for cat, stats in report["by_category"].items():
        if "refusal_accuracy" in stats:
            print(
                f"{cat:<16} {stats['count']:>4} {'-':>10} {'-':>10} {'-':>10} {'-':>10} "
                f"{_pct(stats['refusal_accuracy']):>10}"
            )
        else:
            print(
                f"{cat:<16} {stats['count']:>4} "
                f"{_pct(stats['recall_1hop']):>10} {_pct(stats['recall_2hop']):>10} "
                f"{_pct(stats['mrr_2hop']):>10} {_pct(stats['chapter_hit_2hop']):>10} "
                f"{_pct(stats['false_refusal_rate']):>10}"
            )
    print("=" * 78)


def print_online_report(report: dict[str, Any]) -> None:
    s = report["summary"]
    print("=" * 78)
    print(f"QingMo-BookRAG 评测报告 [ONLINE mode={s['query_mode']} deep_search={s['deep_search']}]")
    print("=" * 78)
    print(
        f"书籍: {s['book']} | 样本总数: {s['total_cases']} "
        f"(书内 {s['in_scope_cases']} / 越界 {s['out_of_scope_cases']}) | "
        f"总耗时: {s['elapsed_ms']} ms"
    )
    print("-" * 78)
    print(f"{'Keyword Recall':<28} {_pct(s['keyword_recall']):>14}")
    print(f"{'Citation Rate':<28} {_pct(s['citation_rate']):>14}")
    print(f"{'Out-of-Scope Refusal Acc':<28} {_pct(s['oos_refusal_accuracy']):>14}")
    print(f"{'In-Scope False-Refusal Rate':<28} {_pct(s['false_refusal_rate']):>14}")
    print(f"{'Latency P50 / P95 (ms)':<28} {s['latency_p50_ms']:>6.1f} / {s['latency_p95_ms']:<6.1f}")
    print("-" * 78)
    print(f"{'分类':<16} {'用例':>4} {'KW Recall':>12} {'Citation':>12} {'拒答/误拒':>12}")
    print("-" * 78)
    for cat, stats in report["by_category"].items():
        if "refusal_accuracy" in stats:
            print(f"{cat:<16} {stats['count']:>4} {'-':>12} {'-':>12} {_pct(stats['refusal_accuracy']):>12}")
        else:
            print(
                f"{cat:<16} {stats['count']:>4} "
                f"{_pct(stats['keyword_recall']):>12} {_pct(stats['citation_rate']):>12} "
                f"{_pct(stats['false_refusal_rate']):>12}"
            )
    print("=" * 78)


def check_strict_thresholds(report: dict[str, Any]) -> list[str]:
    """返回未达标项列表；为空表示全部通过。"""
    s = report["summary"]
    failures: list[str] = []
    if report["mode"] == "offline":
        t = OFFLINE_THRESHOLDS
        if s["recall_at_k_2hop"] < t["recall_at_k_2hop"]:
            failures.append(f"recall_at_k_2hop={s['recall_at_k_2hop']:.4f} < {t['recall_at_k_2hop']}")
        if s["mrr_2hop"] < t["mrr_2hop"]:
            failures.append(f"mrr_2hop={s['mrr_2hop']:.4f} < {t['mrr_2hop']}")
        if s["chapter_hit_rate_2hop"] < t["chapter_hit_rate_2hop"]:
            failures.append(f"chapter_hit_rate_2hop={s['chapter_hit_rate_2hop']:.4f} < {t['chapter_hit_rate_2hop']}")
        if s["oos_refusal_accuracy"] < t["oos_refusal_accuracy"]:
            failures.append(f"oos_refusal_accuracy={s['oos_refusal_accuracy']:.4f} < {t['oos_refusal_accuracy']}")
        if s["false_refusal_rate"] > t["false_refusal_rate"]:
            failures.append(f"false_refusal_rate={s['false_refusal_rate']:.4f} > {t['false_refusal_rate']}")
    else:
        t = ONLINE_THRESHOLDS
        if s["keyword_recall"] < t["keyword_recall"]:
            failures.append(f"keyword_recall={s['keyword_recall']:.4f} < {t['keyword_recall']}")
        if s["oos_refusal_accuracy"] < t["oos_refusal_accuracy"]:
            failures.append(f"oos_refusal_accuracy={s['oos_refusal_accuracy']:.4f} < {t['oos_refusal_accuracy']}")
        if s["false_refusal_rate"] > t["false_refusal_rate"]:
            failures.append(f"false_refusal_rate={s['false_refusal_rate']:.4f} > {t['false_refusal_rate']}")
        if s["citation_rate"] < t["citation_rate"]:
            failures.append(f"citation_rate={s['citation_rate']:.4f} < {t['citation_rate']}")
    return failures


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="QingMo-BookRAG 自动化评测工具")
    p.add_argument("--mode", choices=("offline", "online"), default="offline", help="评测模式：offline（零API）或 online（端到端问答）")
    p.add_argument("--book-file", type=Path, default=DEFAULT_BOOK_FILE, help="离线模式测试书籍路径")
    p.add_argument("--dataset", type=Path, default=DEFAULT_DATASET_FILE, help="黄金评测集 JSON 路径")
    p.add_argument("--book", type=str, default="sample_book.md", help="在线模式目标 workspace 书名")
    p.add_argument(
        "--query-mode",
        choices=("local", "global", "hybrid", "mix", "naive"),
        default="hybrid",
        help="在线模式检索模式",
    )
    p.add_argument("--deep-search", action="store_true", help="在线模式启用 BM25 二跳补强")
    p.add_argument("--chunk-size", type=int, default=480, help="离线模式分块字符数")
    p.add_argument("--chunk-overlap", type=int, default=60, help="离线模式分块重叠字符数")
    p.add_argument("--top-k", type=int, default=5, help="离线模式检索 Top-K")
    p.add_argument("--json-out", type=Path, default=None, help="将完整评测结果保存为 JSON 文件")
    p.add_argument("--strict", action="store_true", help="开启门禁检查，未达阈值时返回非零退出码")
    return p


def main(argv: list[str] | None = None) -> int:
    _configure_stdout()
    args = build_parser().parse_args(argv)
    dataset = _load_dataset(args.dataset)

    if args.mode == "offline":
        report = run_offline_eval(
            book_file=args.book_file,
            dataset=dataset,
            chunk_size=args.chunk_size,
            chunk_overlap=args.chunk_overlap,
            top_k=args.top_k,
        )
        report["dataset_file"] = str(args.dataset)
        print_offline_report(report)
    else:
        report = asyncio.run(
            run_online_eval(
                book=args.book,
                dataset=dataset,
                query_mode=args.query_mode,
                deep_search=args.deep_search,
            )
        )
        report["dataset_file"] = str(args.dataset)
        print_online_report(report)

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON 报告已保存至: {args.json_out}")

    if args.strict:
        failures = check_strict_thresholds(report)
        if failures:
            print("STRICT CHECK FAILED:")
            for f in failures:
                print(f"  - {f}")
            return 1
        print("STRICT CHECK PASSED.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
