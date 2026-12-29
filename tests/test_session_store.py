"""session_store 单元测试：SQLite 持久化会话存储与安全校验。"""
from __future__ import annotations

from pathlib import Path

from src import db, session_store


async def test_create_session_returns_empty_messages(session_dir: Path) -> None:
    s = await session_store.create_session("userA", "alice.txt", "hybrid")
    assert s["id"]
    assert s["user_id"] == "userA"
    assert s["book"] == "alice.txt"
    assert s["mode"] == "hybrid"
    assert s["messages"] == []
    assert s["title"] == ""
    assert (session_dir / db.DB_FILENAME).exists()


async def test_list_sessions_filters_by_user_and_sorts_desc(session_dir: Path) -> None:
    a1 = await session_store.create_session("userA", "a.txt", "hybrid")
    a2 = await session_store.create_session("userA", "b.txt", "hybrid")
    await session_store.create_session("userB", "c.txt", "hybrid")

    items = await session_store.list_sessions("userA")
    assert [it["id"] for it in items] == [a2["id"], a1["id"]]
    assert all(it["user_id"] == "userA" for it in items)


async def test_get_session_cross_user_returns_none(session_dir: Path) -> None:
    s = await session_store.create_session("userA", "alice.txt", "hybrid")
    assert await session_store.get_session(s["id"], "userA") is not None
    assert await session_store.get_session(s["id"], "userB") is None
    assert await session_store.get_session("nonexistent", "userA") is None


async def test_session_id_path_traversal_rejected(session_dir: Path) -> None:
    for bad in ("../etc/passwd", "..\\secret", "a/b", "id with space", "a.json"):
        assert await session_store.get_session(bad, "userA") is None
        assert await session_store.delete_session(bad, "userA") is False
        assert await session_store.append_message(bad, "userA", "user", "hi") is None


async def test_append_message_sets_title_from_first_user_message(session_dir: Path) -> None:
    s = await session_store.create_session("userA", "alice.txt", "hybrid")
    long_question = "请帮我详细分析一下爱丽丝梦游仙境这本书的主要角色和故事情节"
    await session_store.append_message(s["id"], "userA", "user", long_question)
    await session_store.append_message(s["id"], "userA", "assistant", "爱丽丝是主角…")

    got = await session_store.get_session(s["id"], "userA")
    assert got is not None
    assert len(got["messages"]) == 2
    assert got["title"] == long_question[:30]
    assert got["messages"][1]["role"] == "assistant"
    assert got["messages"][1]["refs"] == []


async def test_append_message_with_refs_and_index_sync(session_dir: Path) -> None:
    s = await session_store.create_session("userA", "alice.txt", "hybrid")
    refs = [{"file_path": "alice.txt", "reference_id": "c1"}]
    await session_store.append_message(s["id"], "userA", "user", "问题")
    await session_store.append_message(s["id"], "userA", "assistant", "答复", refs=refs)

    items = await session_store.list_sessions("userA")
    assert items[0]["title"] == "问题"
    got = await session_store.get_session(s["id"], "userA")
    assert got is not None
    assert got["messages"][1]["refs"] == refs


async def test_append_message_wrong_user_returns_none(session_dir: Path) -> None:
    s = await session_store.create_session("userA", "alice.txt", "hybrid")
    result = await session_store.append_message(s["id"], "userB", "user", "hi")
    assert result is None
    got = await session_store.get_session(s["id"], "userA")
    assert got is not None
    assert got["messages"] == []


async def test_delete_session_owner_only(session_dir: Path) -> None:
    s = await session_store.create_session("userA", "alice.txt", "hybrid")
    assert await session_store.delete_session(s["id"], "userB") is False
    assert await session_store.get_session(s["id"], "userA") is not None

    assert await session_store.delete_session(s["id"], "userA") is True
    assert await session_store.get_session(s["id"], "userA") is None
    assert await session_store.list_sessions("userA") == []


async def test_delete_nonexistent_returns_false(session_dir: Path) -> None:
    assert await session_store.delete_session("nope", "userA") is False
