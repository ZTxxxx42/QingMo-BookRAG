"""SAG 启发式 BM25 索引 + 单次检索复用 + 硬拒答分数门槛单元测试（Issue #4）。"""
from __future__ import annotations

from pathlib import Path

import pytest

from config import settings
from src import bm25_index, query


def test_bm25_index_and_iterative_search_cn_en(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "working_dir", tmp_path)
    chunks = [
        "罗辑在面壁计划中被选为第四位面壁者，他悟出了黑暗森林法则。",
        "黑暗森林法则建立在两条公理之上：生存是文明的第一需要，文明不断增长和扩张。",
        "叶文洁在红岸基地向三体世界发送了第一条回复信号。",
        "Alice followed the White Rabbit down the rabbit-hole into Wonderland.",
    ]
    count = bm25_index.index_book_chunks("santi.txt", chunks)
    assert count == 4

    # 中文精确词项召回
    hits = bm25_index.search_bm25("santi.txt", "罗辑 黑暗森林", top_k=2)
    assert len(hits) >= 1
    assert "罗辑" in hits[0]["content"] or "黑暗森林" in hits[0]["content"]

    # 英文召回
    en_hits = bm25_index.search_bm25("santi.txt", "White Rabbit Wonderland", top_k=2)
    assert len(en_hits) == 1
    assert "Alice" in en_hits[0]["content"]

    # 二跳追查（从罗辑段落关联到黑暗森林公理段落）
    multi = bm25_index.iterative_bm25_search("santi.txt", "罗辑 面壁者", top_k=2, max_hops=2)
    joined = "\n".join(h["content"] for h in multi)
    assert "面壁者" in joined
    assert "公理" in joined or len(multi) >= 2


async def test_ask_single_pass_no_double_retrieval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 ask() 只调用一次 aquery_data，不再二次调用 aquery_llm。"""
    monkeypatch.setattr(settings, "working_dir", tmp_path)
    monkeypatch.setattr(settings, "enable_bm25_supplement", False)
    monkeypatch.setattr(settings, "hard_refuse_threshold", 0.3)

    calls = {"aquery_data": 0, "aquery_llm": 0, "query_llm": 0}

    class FakeRag:
        async def aquery_data(self, q, param=None):
            calls["aquery_data"] += 1
            return {
                "data": {
                    "entities": [{"entity_name": "罗辑", "description": "面壁者"}],
                    "relationships": [],
                    "chunks": [{"content": "罗辑提出了黑暗森林威慑。", "rerank_score": 0.85}],
                    "references": [{"reference_id": "c1", "file_path": "santi.txt", "score": 0.85}],
                }
            }

        async def aquery_llm(self, *args, **kwargs):
            calls["aquery_llm"] += 1
            raise AssertionError("不应触发二次检索 aquery_llm")

    class FakePool:
        async def acquire(self, book):
            return FakeRag()

        async def release(self, book):
            pass

    async def fake_get_pool():
        return FakePool()

    async def fake_query_llm(prompt, system_prompt=None, history_messages=None, stream=False):
        calls["query_llm"] += 1
        assert "罗辑提出了黑暗森林威慑" in prompt
        return "罗辑是面壁者，提出了黑暗森林威慑。"

    monkeypatch.setattr(query, "get_pool", fake_get_pool)
    monkeypatch.setattr(query, "_get_query_llm", lambda: _async_return(fake_query_llm))
    monkeypatch.setattr(query, "_make_param", lambda mode, stream, history=None: {})

    res = await query.ask("罗辑是谁？", book="santi.txt")
    assert calls["aquery_data"] == 1
    assert calls["aquery_llm"] == 0
    assert calls["query_llm"] == 1
    assert "黑暗森林" in res["answer"]
    assert len(res["references"]) == 1


async def test_hard_refuse_threshold_enforced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """当最高 rerank 分数低于 hard_refuse_threshold 时，直接硬拒答且不调答复 LLM。"""
    monkeypatch.setattr(settings, "working_dir", tmp_path)
    monkeypatch.setattr(settings, "enable_bm25_supplement", False)
    monkeypatch.setattr(settings, "hard_refuse_threshold", 0.5)

    class LowScoreRag:
        async def aquery_data(self, q, param=None):
            return {
                "data": {
                    "chunks": [{"content": "无关段落", "rerank_score": 0.12}],
                    "references": [{"reference_id": "c1", "file_path": "santi.txt", "score": 0.12}],
                }
            }

    class FakePool:
        async def acquire(self, book):
            return LowScoreRag()

        async def release(self, book):
            pass

    async def fake_get_pool():
        return FakePool()

    async def should_not_call(*args, **kwargs):
        raise AssertionError("低分拒答时不应调用答复 LLM")

    monkeypatch.setattr(query, "get_pool", fake_get_pool)
    monkeypatch.setattr(query, "_get_query_llm", lambda: _async_return(should_not_call))
    monkeypatch.setattr(query, "_make_param", lambda mode, stream, history=None: {})

    res = await query.ask("量子力学股票怎么买？", book="santi.txt")
    assert res["answer"] == settings.hard_refuse_answer
    assert res["references"] == []


async def test_ask_stream_with_bm25_supplement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """主图谱召回为空时，SAG 启发式 BM25 补强兜底并流式输出答复。"""
    monkeypatch.setattr(settings, "working_dir", tmp_path)
    monkeypatch.setattr(settings, "enable_bm25_supplement", True)
    monkeypatch.setattr(settings, "hard_refuse_threshold", 0.2)

    bm25_index.index_book_chunks("santi.txt", ["红岸基地位于大兴安岭雷达峰。"])

    class EmptyRag:
        async def aquery_data(self, q, param=None):
            return {"data": {"entities": [], "relationships": [], "chunks": [], "references": []}}

    class FakePool:
        async def acquire(self, book):
            return EmptyRag()

        async def release(self, book):
            pass

    async def fake_get_pool():
        return FakePool()

    async def fake_stream_llm(prompt, system_prompt=None, history_messages=None, stream=True):
        assert "雷达峰" in prompt

        async def _gen():
            yield "红岸基地位于"
            yield "雷达峰。"

        return _gen()

    monkeypatch.setattr(query, "get_pool", fake_get_pool)
    monkeypatch.setattr(query, "_get_query_llm", lambda: _async_return(fake_stream_llm))
    monkeypatch.setattr(query, "_make_param", lambda mode, stream, history=None: {})

    events = [ev async for ev in query.ask_stream("红岸基地在哪里？", book="santi.txt", deep_search=True)]
    types = [e["type"] for e in events]
    assert "references" in types
    assert "token" in types
    text = "".join(e["content"] for e in events if e["type"] == "token")
    assert text == "红岸基地位于雷达峰。"


async def _async_return(val):
    return val
