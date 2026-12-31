"""端到端测试：用 LightRAG 管线（Memgraph/Neo4j + NanoVectorDB/Qdrant + 远程 Embedding/Rerank/LLM）导入 alice 节选并流式问答。

用法：python scripts/e2e_test.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


async def main() -> None:
    from src.graph_builder import ingest_book
    from src.query import ask_stream

    book_path = "data/books/alice_en.txt"
    book_name = "alice_en.txt"
    print(f"=== 导入 {book_path}（max_chunks=15）===")
    info = await ingest_book(book_path, max_chunks=15)
    print(info)

    print("\n=== 流式问答（hybrid + rerank）===")
    question = "Who are the main characters in this story?"
    print(f"Q: {question}")
    print("A: ", end="", flush=True)
    async for evt in ask_stream(question, book=book_name, mode="hybrid"):
        ev_type = evt.get("type")
        if ev_type == "token":
            print(evt.get("content", ""), end="", flush=True)
        elif ev_type == "refuse":
            print(f"[REFUSE] {evt.get('content', '')}", end="", flush=True)
        elif ev_type == "meta":
            print(f"\n[META] {evt.get('content')}")
    print("\n=== 流式问答完成 ===")


if __name__ == "__main__":
    asyncio.run(main())
