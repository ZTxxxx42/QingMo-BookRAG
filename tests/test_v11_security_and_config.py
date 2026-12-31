"""v1.1 安全防线、配置分层优先级、热重载与路径/Cypher/SSRF 测试。"""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

import config
from src import api, loader, security


@pytest.fixture
def client(session_dir: Path) -> TestClient:
    return TestClient(api.app)


# ---------- 1. 配置优先级 (config.yaml > env > default) 与热重载 ----------


def test_config_priority_yaml_overrides_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """非敏感业务配置必须遵循 config.yaml > 环境变量 > 默认值。"""
    monkeypatch.setenv("LLM_MODEL", "env-model-old")
    monkeypatch.setenv("TOP_K", "99")
    monkeypatch.setattr(config, "_YAML", {"llm_model": "yaml-model-new", "top_k": 25})

    assert config._cfg("LLM_MODEL", "llm_model", "default-model") == "yaml-model-new"
    assert config._cfg("TOP_K", "top_k", 40, int) == 25

    # YAML 缺失时回退到环境变量，环境变量也缺失时回退到默认值
    monkeypatch.setattr(config, "_YAML", {})
    assert config._cfg("LLM_MODEL", "llm_model", "default-model") == "env-model-old"
    monkeypatch.delenv("LLM_MODEL", raising=False)
    assert config._cfg("LLM_MODEL", "llm_model", "default-model") == "default-model"


def test_put_config_hot_reloads_settings_and_triggers_runtime_reload(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PUT /config 立即更新内存 settings、同步环境变量并触发 reload_runtime_state()。"""
    tmp_yaml = tmp_path / "config.yaml"
    monkeypatch.setattr(config, "_CONFIG_YAML", tmp_yaml)

    reload_mock = AsyncMock()
    monkeypatch.setattr("src.routers.config.reload_runtime_state", reload_mock)

    orig_model = config.settings.llm_model
    orig_chars = config.settings.max_context_chars
    orig_rerank = config.settings.min_rerank_score
    orig_env_rerank = os.environ.get("MIN_RERANK_SCORE")
    try:
        resp = client.put(
            "/config",
            json={
                "llm_model": "qwen-plus",
                "max_context_chars": 8800,
                "min_rerank_score": 0.42,
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert set(body["saved"]) == {"llm_model", "max_context_chars", "min_rerank_score"}
        assert body["hot_reloaded"] is True
        assert body["needs_restart"] is False

        # 内存单例已热更新
        assert config.settings.llm_model == "qwen-plus"
        assert config.settings.max_context_chars == 8800
        assert config.settings.min_rerank_score == pytest.approx(0.42)
        assert os.environ.get("MIN_RERANK_SCORE") == "0.42"
        # 触发了运行时状态重载（RagPool / LLM caches / remote clients / driver）
        assert reload_mock.await_count == 1
    finally:
        config.settings.llm_model = orig_model
        config.settings.max_context_chars = orig_chars
        config.settings.min_rerank_score = orig_rerank
        if orig_env_rerank is None:
            os.environ.pop("MIN_RERANK_SCORE", None)
        else:
            os.environ["MIN_RERANK_SCORE"] = orig_env_rerank


def test_put_secrets_hot_reloads_and_sanitizes_newlines(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PUT /config/secrets 剥离换行符防 .env 注入，热更新内存并调用 reload_runtime_state()。"""
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    reload_mock = AsyncMock()
    monkeypatch.setattr("src.routers.config.reload_runtime_state", reload_mock)

    orig_key = config.settings.llm_api_key
    orig_env_key = os.environ.get("LLM_API_KEY")
    try:
        resp = client.put(
            "/config/secrets",
            json={"llm_api_key": "sk-clean\nEVIL_VAR=injected"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["saved"] == ["llm_api_key"]
        assert body["hot_reloaded"] is True
        assert reload_mock.await_count == 1

        env_lines = (tmp_path / ".env").read_text(encoding="utf-8").splitlines()
        assert len(env_lines) == 1
        assert not any(line.startswith("EVIL_VAR=") for line in env_lines)
        assert "\n" not in config.settings.llm_api_key
    finally:
        config.settings.llm_api_key = orig_key
        if orig_env_key is None:
            os.environ.pop("LLM_API_KEY", None)
        else:
            os.environ["LLM_API_KEY"] = orig_env_key


def test_model_presets_use_real_verified_slugs(client: TestClient) -> None:
    """MODEL_PRESETS 应包含真实可用模型 ID，而非虚构 slug。"""
    resp = client.get("/config/presets")
    assert resp.status_code == 200
    presets = resp.json()
    extract_models = {p["model"] for p in presets["extract_llm"]}
    emb_models = {p["model"] for p in presets["embedding"]}
    rerank_models = {p["model"] for p in presets["rerank"] if p.get("model")}
    assert {"deepseek-chat", "qwen-plus", "gpt-4o-mini"}.issubset(extract_models)
    assert "BAAI/bge-m3" in emb_models
    assert "BAAI/bge-reranker-v2-m3" in rerank_models


async def test_reload_runtime_state_invokes_all_reset_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 reload_runtime_state() 实际联动重置 LLM 缓存、远程客户端、RagPool 与图驱动。"""
    from src import query, remote_models, runtime

    pool_invalidated = {"count": 0}
    driver_closed = {"count": 0}

    class FakePool:
        async def invalidate_all(self) -> None:
            pool_invalidated["count"] += 1

    async def fake_close_driver() -> None:
        driver_closed["count"] += 1

    query._rewrite_llm = object()
    query._query_llm = object()
    cli = remote_models._get_rerank_client()
    assert not cli.is_closed

    monkeypatch.setattr("src.rag_pool.get_pool", AsyncMock(return_value=FakePool()))
    monkeypatch.setattr("src.neo4j_client.close_async_driver", fake_close_driver)

    await runtime.reload_runtime_state()

    assert query._rewrite_llm is None
    assert query._query_llm is None
    assert cli.is_closed
    assert pool_invalidated["count"] == 1
    assert driver_closed["count"] == 1


# ---------- 2. 管理员令牌鉴权 (ADMIN_API_TOKEN) ----------


def test_admin_auth_enforcement_and_open_mode(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADMIN_API_TOKEN 开启时拦截未鉴权写/管理端点，支持 X-Admin-Token 与 Bearer；关闭时开放。"""
    monkeypatch.setattr(config, "_CONFIG_YAML", tmp_path / "config.yaml")
    monkeypatch.setattr(config.settings, "graph_storage", "MemgraphStorage")
    monkeypatch.setattr("src.routers.config.reload_runtime_state", AsyncMock())
    monkeypatch.setattr(
        "src.routers.graph.cypher_query_async",
        AsyncMock(return_value=[{"ok": 1}]),
    )

    # 1) 关闭鉴权：GET /config 返回 auth_enabled=False，写接口直接 200
    monkeypatch.setattr(config.settings, "admin_api_token", "")
    assert client.get("/config").json()["auth_enabled"] is False
    assert client.get("/metrics/recent").status_code == 200
    assert (
        client.post("/cypher", json={"cypher": "MATCH (n) RETURN n LIMIT 1"}).status_code
        == 200
    )

    # 2) 开启鉴权
    monkeypatch.setattr(config.settings, "admin_api_token", "super-secret-admin-token")
    assert client.get("/config").json()["auth_enabled"] is True

    # 缺少 token -> 全部 401
    protected_calls = [
        ("PUT", "/config", {"json": {"top_k": 30}}),
        ("PUT", "/config/secrets", {"json": {"llm_api_key": "sk-abc"}}),
        ("POST", "/config/test-connection", {"json": {"target": "ocr", "engine": "legacy"}}),
        ("GET", "/metrics/recent", {}),
        ("POST", "/cypher", {"json": {"cypher": "MATCH (n) RETURN n LIMIT 1"}}),
        ("POST", "/ingest", {"json": {"file": "a.txt"}}),
        ("POST", "/ingest/async", {"json": {"file": "a.txt"}}),
        ("POST", "/documents/upsert", {"json": {"file": "a.txt"}}),
        ("DELETE", "/documents/a.txt", {}),
        ("POST", "/documents/a.txt/refresh", {"json": {}}),
        ("POST", "/entities/Alice/edit?book=a.txt", {"json": {"description": "x"}}),
        ("DELETE", "/entities/Alice?book=a.txt", {}),
        ("POST", "/relations/edit?source=A&target=B&book=a.txt", {"json": {"weight": 1.0}}),
        ("DELETE", "/relations?source=A&target=B&book=a.txt", {}),
    ]
    for method, url, kwargs in protected_calls:
        r = client.request(method, url, **kwargs)
        assert r.status_code == 401, f"{method} {url} 应返回 401，实际 {r.status_code}"

    # 错误 token -> 401
    r_wrong = client.get("/metrics/recent", headers={"X-Admin-Token": "wrong-token"})
    assert r_wrong.status_code == 401

    # 正确 X-Admin-Token -> 200
    r_ok_hdr = client.get(
        "/metrics/recent", headers={"X-Admin-Token": "super-secret-admin-token"}
    )
    assert r_ok_hdr.status_code == 200

    # 正确 Authorization: Bearer -> 200
    r_ok_bearer = client.post(
        "/config/test-connection",
        json={"target": "ocr", "engine": "legacy"},
        headers={"Authorization": "Bearer super-secret-admin-token"},
    )
    assert r_ok_bearer.status_code == 200
    assert r_ok_bearer.json()["ok"] is True


# ---------- 3. SSRF 防护与 Qdrant test-connection ----------


def test_ssrf_blocks_metadata_schemes_and_private_ips(monkeypatch: pytest.MonkeyPatch) -> None:
    """云元数据与非法协议始终阻断；内网/环回随 allow_private_test_urls 开关控制。"""
    # 即使允许内网测试，云元数据 / link-local / 非法协议仍必须阻断
    monkeypatch.setattr(config.settings, "allow_private_test_urls", True)
    for bad in (
        "http://169.254.169.254/latest/meta-data/",
        "http://169.254.0.1/test",
        "http://[fd00:ec2::254]/latest/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "file:///etc/passwd",
        "ftp://example.com/file",
        "javascript:alert(1)",
        "",
    ):
        with pytest.raises(ValueError):
            security.validate_outbound_url(bad, ("http", "https"))

    # 允许内网时，localhost/127.0.0.1/10.x 放行
    assert security.validate_outbound_url("http://127.0.0.1:11434/v1") == "http://127.0.0.1:11434/v1"
    assert security.validate_outbound_url("bolt://localhost:7687", ("bolt", "neo4j")) == "bolt://localhost:7687"

    # 关闭 allow_private_test_urls 后，内网与环回必须阻断
    monkeypatch.setattr(config.settings, "allow_private_test_urls", False)
    for priv in (
        "http://127.0.0.1:11434/v1",
        "http://localhost:5001/health",
        "http://10.0.0.5:6333",
        "http://192.168.1.10:8000",
        "http://169.254.169.254/latest/meta-data/",
    ):
        with pytest.raises(ValueError):
            security.validate_outbound_url(priv, ("http", "https"))


def test_test_connection_blocks_ssrf_and_passes_qdrant_api_key(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """test-connection 拦截 SSRF 地址返回 400，且 Qdrant 检测读取 base_url 与 api-key 头。"""
    r_ssrf = client.post(
        "/config/test-connection",
        json={
            "target": "vector",
            "engine": "QdrantVectorDBStorage",
            "base_url": "http://169.254.169.254",
        },
    )
    assert r_ssrf.status_code == 400
    assert r_ssrf.json()["ok"] is False

    r_file = client.post(
        "/config/test-connection",
        json={"target": "ocr", "engine": "docling", "base_url": "file:///etc/passwd"},
    )
    assert r_file.status_code == 400
    assert r_file.json()["ok"] is False

    # 模拟 Qdrant 正常连通，核实使用 base_url 与 api-key 请求头
    captured: dict = {}

    class FakeResp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

    async def fake_get(self, url: str, headers: dict | None = None, **kwargs):
        captured["url"] = url
        captured["headers"] = headers or {}
        return FakeResp()

    monkeypatch.setattr(config.settings, "allow_private_test_urls", True)
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    r_qdrant = client.post(
        "/config/test-connection",
        json={
            "target": "vector",
            "engine": "QdrantVectorDBStorage",
            "base_url": "http://127.0.0.1:16333",
            "api_key": "qdrant-secret-key",
        },
    )
    assert r_qdrant.status_code == 200
    assert r_qdrant.json()["ok"] is True
    assert captured["url"] == "http://127.0.0.1:16333/collections"
    assert captured["headers"].get("api-key") == "qdrant-secret-key"


# ---------- 4. 路径穿越拦截 (/ingest, /ingest/async, /documents/upsert) ----------


def test_resolve_book_path_strict_dir_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    books_dir = tmp_path / "books"
    books_dir.mkdir()
    ok_book = books_dir / "valid.txt"
    ok_book.write_text("hello", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")

    monkeypatch.setattr(loader, "DATA_DIR", books_dir)

    assert loader.resolve_book_path("valid.txt", strict_dir=True) == ok_book.resolve()
    with pytest.raises(ValueError):
        loader.resolve_book_path("../secret.txt", strict_dir=True)
    with pytest.raises(ValueError):
        loader.resolve_book_path(str(outside), strict_dir=True)


def test_web_ingest_routes_reject_path_traversal(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Web 导入端点严格拒绝 ../ 与越界绝对路径，且错误消息不泄露宿主机路径。"""
    books_dir = tmp_path / "books"
    books_dir.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    monkeypatch.setattr(loader, "DATA_DIR", books_dir)

    bad_paths = [
        "../outside.txt",
        "..\\outside.txt",
        str(outside),
        "/etc/passwd",
    ]
    for endpoint in ("/ingest", "/ingest/async", "/documents/upsert"):
        for bad in bad_paths:
            r = client.post(endpoint, json={"file": bad})
            assert r.status_code == 400, f"{endpoint} file={bad} 应返回 400，实际 {r.status_code}"
            assert str(tmp_path) not in r.text, "错误详情不应泄露宿主机路径"

    # 同样测试目录/空路径保护（不返回 500）
    for bad_dir in ("", "."):
        r = client.post("/ingest", json={"file": bad_dir})
        assert r.status_code in (400, 404, 422), f"/ingest file={bad_dir!r} 不应放行: {r.status_code}"


# ---------- 5. Cypher 严格只读护栏（CALL / 分号 / 管理指令） ----------


def test_cypher_rejects_call_semicolon_and_admin_keywords(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cypher 端点必须拦截 CALL 过程调用、分号多语句及管理关键字。"""
    monkeypatch.setattr(config.settings, "graph_storage", "MemgraphStorage")
    blocked = [
        "CALL db.labels()",
        "CALL mg.procedures() YIELD name RETURN name",
        "MATCH (n) CALL { WITH n RETURN n } RETURN n",
        "MATCH (n) RETURN n; MATCH (m) RETURN m",
        "MATCH (n) RETURN n;",
        "LOAD CSV FROM 'http://169.254.169.254/latest' AS row RETURN row",
        "FREE MEMORY",
        "DUMP DATABASE",
        "GRANT ALL ON GRAPH * TO evil",
        "   ",
    ]
    for q in blocked:
        r = client.post("/cypher", json={"cypher": q})
        assert r.status_code == 400, f"未拦截危险 Cypher: {q!r} -> {r.status_code}"
