"""文件上传接口与 SQLite 任务持久化单元测试（Issue #3 & #6）。"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import api, task_store


def test_upload_document_and_validation(tmp_path: Path, session_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    books_dir = tmp_path / "books"
    books_dir.mkdir()
    monkeypatch.setattr("src.routers.documents.DATA_DIR", books_dir)

    client = TestClient(api.app)

    # 1) 合法上传（不自动触发 ingest，只验证落盘与文件名清洗）
    r = client.post(
        "/documents/upload",
        files={"file": ("三体 测试!.txt", "罗辑与黑暗森林".encode("utf-8"), "text/plain")},
        data={"auto_ingest": "false"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["filename"] == "三体_测试.txt"
    assert body["status"] == "uploaded"
    assert (books_dir / "三体_测试.txt").read_text(encoding="utf-8") == "罗辑与黑暗森林"

    # 2) 不支持的扩展名被拒绝
    r_bad = client.post(
        "/documents/upload",
        files={"file": ("malware.exe", b"MZ...", "application/octet-stream")},
        data={"auto_ingest": "false"},
    )
    assert r_bad.status_code == 400

    # 3) 空文件被拒绝
    r_empty = client.post(
        "/documents/upload",
        files={"file": ("empty.txt", b"", "text/plain")},
        data={"auto_ingest": "false"},
    )
    assert r_empty.status_code == 400


async def test_task_store_persistence_and_recovery(session_dir: Path) -> None:
    t1 = await task_store.create_task("task-001", kind="ingest", file_path="a.txt")
    assert t1["status"] == "running"

    got = await task_store.get_task("task-001")
    assert got is not None
    assert got["kind"] == "ingest"

    # 模拟服务重启：running 任务被标记为 failed
    recovered = await task_store.mark_interrupted_tasks()
    assert recovered == 1
    got_after = await task_store.get_task("task-001")
    assert got_after is not None
    assert got_after["status"] == "failed"
    assert "重启" in (got_after["error"] or "")

    # 正常完成任务
    await task_store.create_task("task-002", kind="upsert", file_path="b.txt")
    await task_store.finish_task("task-002", {"chunks": 12})
    got2 = await task_store.get_task("task-002")
    assert got2 is not None
    assert got2["status"] == "done"
    assert got2["result"] == {"chunks": 12}

    # 通过 API 查询任务状态
    client = TestClient(api.app)
    r = client.get("/tasks/task-002")
    assert r.status_code == 200
    assert r.json()["status"] == "done"
    assert client.get("/tasks/not-exist").status_code == 404
