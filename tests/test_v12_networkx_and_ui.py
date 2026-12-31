"""v1.2 零容器 NetworkXStorage 后端、CONFIG_YAML_PATH、Docker 编排与青墨书斋前端契约测试。"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import networkx as nx
import pytest
import yaml
from fastapi.testclient import TestClient

import config
from config import Settings, settings
from src import api, graph_view, maintenance, query


def _write_sample_graphml(working_dir: Path, book: str) -> Path:
    """在临时工作目录写入包含带引号节点 ID 与多跳关系的真实 GraphML 文件。"""
    ws = working_dir / book
    ws.mkdir(parents=True, exist_ok=True)
    # 模拟已入库文档标识（供 /stats、/graph、/graph/top 的 ensure_book_exists 校验）
    (ws / "kv_store_doc_status.json").write_text("{}", encoding="utf-8")

    g = nx.Graph()
    g.add_node('"林致远"', entity_type='"PERSON"', description='"青墨天文台创始人"')
    g.add_node('"青墨天文台"', entity_type='"ORGANIZATION"', description='"苍麓山顶观象台"')
    g.add_node('"墨镜一号"', entity_type='"DEVICE"', description='"ZEISS-37B 折射望远镜"')
    g.add_node('"耶拿工坊"', entity_type='"LOCATION"', description='"精密光学镜片制造工坊"')
    g.add_node('"孤立节点"', entity_type='"CONCEPT"', description='"未连接的测试节点"')

    g.add_edge('"林致远"', '"青墨天文台"', type='"FOUNDED"', description='"1937 年筹建"', weight=3.0)
    g.add_edge('"青墨天文台"', '"墨镜一号"', type='"EQUIPPED_WITH"', description='"主镜安装"', weight=2.0)
    g.add_edge('"墨镜一号"', '"耶拿工坊"', type='"MADE_BY"', description='"光学磨制"', weight=1.5)

    gpath = ws / "graph_chunk_entity_relation.graphml"
    nx.write_graphml(g, gpath)
    return gpath


# ---------- 1. 默认 NetworkXStorage 与 CONFIG_YAML_PATH 覆盖 ----------


def test_default_graph_storage_is_networkx_and_config_yaml_path_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未覆写 env/yaml 时默认 graph_storage 必须为 NetworkXStorage；CONFIG_YAML_PATH 可自定义路径并自动建父目录。"""
    monkeypatch.delenv("GRAPH_STORAGE", raising=False)
    monkeypatch.setattr(config, "_YAML", {})
    fresh = Settings()
    assert fresh.graph_storage == "NetworkXStorage"
    assert fresh.vector_storage == "NanoVectorDBStorage"

    # CONFIG_YAML_PATH 支持绝对路径与相对路径
    custom_abs = tmp_path / "nested_cfg" / "dir" / "custom_config.yaml"
    monkeypatch.setenv("CONFIG_YAML_PATH", str(custom_abs))
    assert config._resolve_config_yaml() == custom_abs

    monkeypatch.setenv("CONFIG_YAML_PATH", ".qingmo_config/config.yaml")
    assert config._resolve_config_yaml() == config.PROJECT_ROOT / ".qingmo_config" / "config.yaml"

    monkeypatch.delenv("CONFIG_YAML_PATH", raising=False)
    assert config._resolve_config_yaml() == config.PROJECT_ROOT / "config.yaml"

    # save_config_updates 在父目录不存在时自动创建并写入
    monkeypatch.setattr(config, "_CONFIG_YAML", custom_abs)
    orig_top_k = settings.top_k
    try:
        res = config.save_config_updates({"top_k": 35})
        assert "top_k" in res["saved"]
        assert custom_abs.exists()
        loaded = yaml.safe_load(custom_abs.read_text(encoding="utf-8"))
        assert loaded["top_k"] == 35
    finally:
        settings.top_k = orig_top_k


# ---------- 2. NetworkXStorage GraphML 往返测试（stats / top / subgraph / 空文件） ----------


async def test_networkx_graphml_roundtrip_stats_top_and_subgraph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 GraphML 往返验证 graph_stats_async/sync、get_top_entities、get_subgraph(depth 1 & 2, 引号剥离)。"""
    monkeypatch.setattr(settings, "working_dir", tmp_path)
    monkeypatch.setattr(settings, "graph_storage", "NetworkXStorage")

    # 防止任何路径偷偷触碰 Bolt 驱动
    bolt_fail = AsyncMock(side_effect=AssertionError("NetworkXStorage 模式不应调用 Bolt"))
    monkeypatch.setattr(graph_view, "run_read_cypher", bolt_fail)
    monkeypatch.setattr(query, "run_read_cypher", bolt_fail)

    _write_sample_graphml(tmp_path, "obs.md")
    _write_sample_graphml(tmp_path, "book2.txt")

    # 1) 单书与全库统计（async + sync）
    st_one = await query.graph_stats_async(book="obs.md")
    assert st_one == {
        "node_counts_by_label": {"obs.md": 5},
        "total_nodes": 5,
        "total_relationships": 3,
    }
    st_sync = query.graph_stats(book="obs.md")
    assert st_sync == st_one

    st_all = await query.graph_stats_async(book=None)
    assert st_all["total_nodes"] == 10
    assert st_all["total_relationships"] == 6
    assert st_all["node_counts_by_label"] == {"book2.txt": 5, "obs.md": 5}

    # 2) 高频实体按度数降序，且外层双引号被干净剥离
    top = await graph_view.get_top_entities("obs.md", limit=3)
    assert top["edges"] == []
    assert len(top["nodes"]) == 3
    top_names = [n["id"] for n in top["nodes"]]
    assert all(not name.startswith('"') and not name.endswith('"') for name in top_names)
    # 青墨天文台与墨镜一号度数为 2，排在前面
    assert set(top_names[:2]) == {"青墨天文台", "墨镜一号"}
    assert top["nodes"][0]["degree"] == 2
    assert top["nodes"][0]["label"] in {"ORGANIZATION", "DEVICE"}
    assert top["nodes"][0]["description"]

    # 3) depth=1 子图：从“林致远”出发，命中林致远 + 青墨天文台，不含 2 跳的“墨镜一号”
    sub1 = await graph_view.get_subgraph("林致远", book="obs.md", depth=1, limit=50)
    ids1 = {n["id"] for n in sub1["nodes"]}
    assert ids1 == {"林致远", "青墨天文台"}
    assert len(sub1["edges"]) == 1
    assert sub1["edges"][0]["type"] == "FOUNDED"
    assert sub1["edges"][0]["weight"] == 3
    assert sub1["center"] == "林致远"

    # 4) depth=2 子图：延伸到 2 跳的“墨镜一号”，不含 3 跳的“耶拿工坊”
    sub2 = await graph_view.get_subgraph("林致远", book="obs.md", depth=2, limit=50)
    ids2 = {n["id"] for n in sub2["nodes"]}
    assert ids2 == {"林致远", "青墨天文台", "墨镜一号"}
    assert len(sub2["edges"]) == 2
    # 验证节点度数为子图内连线数
    deg_by_id = {n["id"]: n["degree"] for n in sub2["nodes"]}
    assert deg_by_id["青墨天文台"] == 2
    assert deg_by_id["林致远"] == 1

    # 5) 大小写无关子串匹配 + 端点路由集成验证
    client = TestClient(api.app)
    r_stats = client.get("/stats", params={"book": "obs.md"})
    assert r_stats.status_code == 200
    assert r_stats.json()["total_nodes"] == 5

    r_top = client.post("/graph/top", json={"book": "obs.md", "limit": 5})
    assert r_top.status_code == 200
    assert len(r_top.json()["nodes"]) == 5

    r_sub = client.post("/graph", json={"book": "obs.md", "entity": "墨镜", "depth": 1, "limit": 20})
    assert r_sub.status_code == 200
    sub_ids = {n["id"] for n in r_sub.json()["nodes"]}
    assert {"墨镜一号", "青墨天文台", "耶拿工坊"} == sub_ids
    assert bolt_fail.await_count == 0


async def test_networkx_missing_or_empty_graphml_returns_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GraphML 文件缺失或为空图时必须优雅返回空结构，不抛异常也不碰 Bolt。"""
    monkeypatch.setattr(settings, "working_dir", tmp_path)
    monkeypatch.setattr(settings, "graph_storage", "NetworkXStorage")

    # 完全不存在的书
    assert await query.graph_stats_async(book="missing.txt") == {
        "node_counts_by_label": {"missing.txt": 0},
        "total_nodes": 0,
        "total_relationships": 0,
    }
    assert await graph_view.get_top_entities("missing.txt", limit=10) == {"nodes": [], "edges": []}
    assert await graph_view.get_subgraph("Alice", book="missing.txt", depth=1) == {
        "nodes": [],
        "edges": [],
        "center": "Alice",
    }

    # 存在但为空图
    empty_ws = tmp_path / "empty.txt"
    empty_ws.mkdir()
    nx.write_graphml(nx.Graph(), empty_ws / "graph_chunk_entity_relation.graphml")
    assert await query.graph_stats_async(book="empty.txt") == {
        "node_counts_by_label": {"empty.txt": 0},
        "total_nodes": 0,
        "total_relationships": 0,
    }
    assert await graph_view.get_top_entities("empty.txt", limit=10) == {"nodes": [], "edges": []}
    assert await graph_view.get_subgraph("Anything", book="empty.txt", depth=1) == {
        "nodes": [],
        "edges": [],
        "center": "Anything",
    }


# ---------- 3. /cypher 在 NetworkXStorage 与 MemgraphStorage 下的行为 ----------


def test_cypher_returns_400_in_networkx_and_200_in_memgraph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = TestClient(api.app)

    # NetworkXStorage 默认模式 -> 友好 HTTP 400
    monkeypatch.setattr(settings, "graph_storage", "NetworkXStorage")
    r_nx = client.post("/cypher", json={"cypher": "MATCH (n) RETURN n LIMIT 5"})
    assert r_nx.status_code == 400
    detail = r_nx.json()["detail"]
    assert "NetworkX" in detail
    assert "Memgraph" in detail or "Neo4j" in detail

    # MemgraphStorage 模式 -> 通过 mock 成功返回 200
    monkeypatch.setattr(settings, "graph_storage", "MemgraphStorage")
    monkeypatch.setattr(
        "src.routers.graph.cypher_query_async",
        AsyncMock(return_value=[{"n": "林致远"}]),
    )
    r_mg = client.post("/cypher", json={"cypher": "MATCH (n) RETURN n LIMIT 5"})
    assert r_mg.status_code == 200
    assert r_mg.json() == {"rows": [{"n": "林致远"}], "total": 1}


# ---------- 4. /config/test-connection 与 /config/presets 零容器支持 ----------


def test_config_test_connection_and_presets_for_networkx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "working_dir", tmp_path)
    monkeypatch.setattr(settings, "graph_storage", "NetworkXStorage")

    client = TestClient(api.app)

    # Presets 首位必须是 NetworkXStorage
    r_presets = client.get("/config/presets")
    assert r_presets.status_code == 200
    graph_presets = r_presets.json()["storage"]["graph"]
    assert graph_presets[0]["id"] == "NetworkXStorage"

    # test-connection graph=NetworkXStorage 直接返回 ok=True 且不依赖 Bolt
    r_conn = client.post(
        "/config/test-connection",
        json={"target": "graph", "engine": "NetworkXStorage"},
    )
    assert r_conn.status_code == 200
    body = r_conn.json()
    assert body["ok"] is True
    assert "NetworkX" in body["detail"]
    # 探测文件应已清理干净
    assert not (tmp_path / ".nx_write_probe").exists()


# ---------- 5. delete_document 在 NetworkXStorage 下跳过 Bolt 写库 ----------


async def test_delete_document_in_networkx_mode_skips_bolt_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "working_dir", tmp_path)
    monkeypatch.setattr(settings, "graph_storage", "NetworkXStorage")

    _write_sample_graphml(tmp_path, "to_delete.md")
    assert (tmp_path / "to_delete.md").exists()

    class FakePool:
        async def invalidate(self, workspace: str) -> None:
            return None

    class FakeRag:
        async def initialize_storages(self) -> None:
            return None

        async def finalize_storages(self) -> None:
            return None

    bolt_write = AsyncMock(side_effect=AssertionError("NetworkXStorage 模式删除文档不得调用 run_write_cypher"))
    monkeypatch.setattr("src.neo4j_client.run_write_cypher", bolt_write)
    monkeypatch.setattr("src.rag_pool.get_pool", AsyncMock(return_value=FakePool()))
    monkeypatch.setattr("src.graph_builder._build_rag", lambda workspace="": FakeRag())

    res = await maintenance.delete_document("to_delete.md")
    assert res["status"] == "deleted"
    assert not (tmp_path / "to_delete.md").exists()
    assert bolt_write.await_count == 0

    # 对照：切到 MemgraphStorage 时会调用 run_write_cypher 兜底清理
    monkeypatch.setattr(settings, "graph_storage", "MemgraphStorage")
    _write_sample_graphml(tmp_path, "to_delete_mg.md")
    mg_bolt_write = AsyncMock(return_value=[])
    monkeypatch.setattr("src.neo4j_client.run_write_cypher", mg_bolt_write)
    res_mg = await maintenance.delete_document("to_delete_mg.md")
    assert res_mg["status"] == "deleted"
    assert mg_bolt_write.await_count == 1


# ---------- 6. Docker Compose 单容器与目录配置挂载契约 ----------


def test_docker_compose_single_container_default_and_config_dir_mount() -> None:
    root = Path(__file__).resolve().parent.parent
    compose = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]

    # 默认无 profile 启动的服务仅包含 app
    default_services = [name for name, cfg in services.items() if not cfg.get("profiles")]
    assert default_services == ["app"]

    # memgraph 必须已移入 profiles: ["memgraph"]
    assert "memgraph" in (services["memgraph"].get("profiles") or [])
    # app 不得 depends_on memgraph
    assert "depends_on" not in services["app"]

    # 目录级配置挂载 + CONFIG_YAML_PATH
    app_env = services["app"].get("environment") or {}
    assert app_env.get("CONFIG_YAML_PATH") == "/app/config/config.yaml"
    app_vols = services["app"].get("volumes") or []
    assert any("./.qingmo_config:/app/config" in str(v) for v in app_vols)
    assert not any("./config.yaml:/app/config.yaml" in str(v) for v in app_vols)


# ---------- 7. 前端 v1.2 静态契约测试 ----------


def test_frontend_v12_contracts_networkx_branding_and_ux() -> None:
    root = Path(__file__).resolve().parent.parent
    html = (root / "static" / "index.html").read_text(encoding="utf-8")
    js = (root / "static" / "app.js").read_text(encoding="utf-8")
    css = (root / "static" / "app.css").read_text(encoding="utf-8")

    # 品牌与标题
    assert "<title>青墨书斋" in html
    assert "青墨书斋" in html

    # 零容器 NetworkXStorage 选项与 zero 预设
    assert '<option value="zero">' in html
    assert '<option value="NetworkXStorage">' in html
    assert 'id="cypher-nx-note"' in html

    # 新增 UX 控件（停止生成、图谱缩放/适应、实体检查器关闭、抽屉遮罩）
    assert 'id="btn-stop"' in html
    assert 'id="btn-graph-zoom-in"' in html
    assert 'id="btn-graph-zoom-out"' in html
    assert 'id="btn-graph-fit"' in html
    assert 'id="sidebar-backdrop"' in html

    # JS 关键安全与 v1.2 功能契约
    assert "DOMPurify" in js
    assert "AbortController" in js
    assert "sessionIdOf" in js
    assert "NetworkXStorage" in js
    assert 'return "zero"' in js
    assert "getGraphThemePalette" in js
    assert "updateCypherStorageNotice" in js
    assert "stopStreaming" in js

    # CSS 宣纸墨韵色板与暗色主题变量
    assert "#F7F5EE" in css or "#f7f5ee" in css
    assert "#164E5E" in css or "#164e5e" in css
    assert '[data-theme="dark"]' in css
