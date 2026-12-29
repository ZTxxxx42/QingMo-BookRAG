"""Issue #7：存储收敛、模型/OCR 自由选择与可视化配置中心测试。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import config
from src.api import app


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_settings_page_renders_html(client: TestClient):
    for path in ("/", "/settings"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert "text/html" in resp.headers.get("content-type", "")
        body = resp.text
        assert "配置中心" in body
        assert "存储架构收敛" in body
        assert "PDF / OCR 解析" in body
        assert "测试连通性" in body
        assert "sel-extract_llm" in body
        assert "advanced-panel" in body

    assert client.get("/static/app.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200


def test_config_snapshot_masks_secrets_and_exposes_status(client: TestClient, monkeypatch):
    monkeypatch.setattr(config.settings, "llm_api_key", "sk-test-secret-do-not-leak")
    monkeypatch.setattr(config.settings, "rerank_api_key", "sk-YOUR_SILICONFLOW_KEY")

    resp = client.get("/config")
    assert resp.status_code == 200
    data = resp.json()

    assert "groups" in data
    assert "values" in data
    assert "secret_status" in data

    # 绝不泄露明文密钥
    assert "sk-test-secret-do-not-leak" not in resp.text
    assert "llm_api_key" not in data["values"]
    assert data["secret_status"]["llm_api_key"] is True
    assert data["secret_status"]["rerank_api_key"] is False

    # 新字段出现在 values 中
    assert "graph_storage" in data["values"]
    assert "vector_storage" in data["values"]
    assert "pdf_parser_engine" in data["values"]


def test_config_presets_cover_all_categories(client: TestClient):
    resp = client.get("/config/presets")
    assert resp.status_code == 200
    data = resp.json()
    for key in ("extract_llm", "query_llm", "embedding", "rerank", "ocr", "storage"):
        assert key in data
        assert len(data[key]) >= 2


def test_put_config_persists_non_secret_and_skips_secrets(client: TestClient, tmp_path, monkeypatch):
    tmp_yaml = tmp_path / "config.yaml"
    monkeypatch.setattr(config, "_CONFIG_YAML", tmp_yaml)
    orig_graph = config.settings.graph_storage
    orig_vector = config.settings.vector_storage
    orig_ocr = config.settings.pdf_parser_engine
    try:
        resp = client.put(
            "/config",
            json={
                "graph_storage": "MemgraphStorage",
                "vector_storage": "NanoVectorDBStorage",
                "pdf_parser_engine": "docling",
                "llm_api_key": "sk-should-be-skipped",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert set(body["saved"]) == {"graph_storage", "vector_storage", "pdf_parser_engine"}
        assert "llm_api_key" in body["skipped"]
        yaml_text = tmp_yaml.read_text(encoding="utf-8")
        assert "MemgraphStorage" in yaml_text
        assert "NanoVectorDBStorage" in yaml_text
        assert "docling" in yaml_text
        assert "sk-should-be-skipped" not in yaml_text
    finally:
        config.settings.graph_storage = orig_graph
        config.settings.vector_storage = orig_vector
        config.settings.pdf_parser_engine = orig_ocr


def test_put_secrets_writes_only_whitelisted_keys_to_env(client: TestClient, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    orig_key = config.settings.llm_api_key
    try:
        resp = client.put(
            "/config/secrets",
            json={
                "llm_api_key": "sk-user-supplied-dummy",
                "unknown_field": "bad",
                "rerank_api_key": "***",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["saved"] == ["llm_api_key"]
        assert set(body["skipped"]) == {"unknown_field", "rerank_api_key"}

        env_text = (tmp_path / ".env").read_text(encoding="utf-8")
        assert "LLM_API_KEY=sk-user-supplied-dummy" in env_text
        assert "unknown_field" not in env_text
    finally:
        config.settings.llm_api_key = orig_key


def test_connection_check_local_vector_and_ocr(client: TestClient):
    r_vec = client.post(
        "/config/test-connection",
        json={"target": "vector", "engine": "NanoVectorDBStorage"},
    )
    assert r_vec.status_code == 200
    assert r_vec.json()["ok"] is True

    r_ocr = client.post(
        "/config/test-connection",
        json={"target": "ocr", "engine": "legacy"},
    )
    assert r_ocr.status_code == 200
    assert r_ocr.json()["ok"] is True
