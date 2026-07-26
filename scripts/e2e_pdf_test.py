"""端到端测试：PDF ingest 走 Docling 智能解析路由 + 流式问答。

前置：
    1. docker compose up -d        # 含 docling 服务
    2. curl http://localhost:5001/docs  # Docling 可达
    3. D:/miniforge/envs/my_env/python.exe scripts/make_test_pdf.py   # 生成 _test_smoke.pdf（已随脚本）

用法：
    D:/miniforge/envs/my_env/python.exe scripts/e2e_pdf_test.py [--book data/books/<your>.pdf]
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


async def main() -> None:
    from src.graph_builder import ingest_book
    from src.query import ask_stream

    book = sys.argv[sys.argv.index("--book") + 1] if "--book" in sys.argv else "data/books/_test_smoke.pdf"
    print(f"=== PDF 导入 {book}（走 LightRAG FileProcessingPipeline → Docling）===")
    info = await ingest_book(book)
    print(info)
    assert info.get("parser") == "docling", f"PDF 应走 docling 路由，实际 parser={info.get('parser')}"

    print("\n=== 流式问答（hybrid）===")
    question = "Who are the characters and where are they located?"
    print(f"Q: {question}")
    print("A: ", end="", flush=True)
    async for chunk in ask_stream(question, mode="hybrid", book=Path(book).name):
        print(chunk, end="", flush=True)
    print("\n\n=== PDF e2e 完成 ===")


if __name__ == "__main__":
    asyncio.run(main())