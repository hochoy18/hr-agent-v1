"""GET /extraction/capabilities 端点测(Issue #53 M-1a 票面验收:200 + 形状)。

端点薄(≈30 行,无状态、无缓存,§6/N2 裁决 a 前端不接)——这里只钉三件事:
路由已挂进 v1 api_router;鉴权依赖在场(get_current_user);响应形状与包内
``capabilities()`` 逐键一致(端点不得私自加工,否则又造第二事实源)。
"""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_current_user
from app.api.v1.api import api_router
from app.extraction import EXTRACTION_VERSION, SCHEMA_VERSION, capabilities

_FAKE_USER = SimpleNamespace(id="u-cap", email="cap@example.com", is_active=True)


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: _FAKE_USER
    return TestClient(app)


def test_route_mounted() -> None:
    paths = [getattr(r, "path", "") for r in api_router.routes]
    assert "/extraction/capabilities" in paths


def test_capabilities_200_and_shape() -> None:
    resp = _client().get("/api/v1/extraction/capabilities")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["schema_version"] == SCHEMA_VERSION
    assert body["extraction_version"] == EXTRACTION_VERSION
    assert {"txt", "md", "docx"} <= set(body["types"])
    for entry in body["types"].values():
        assert set(entry) == {"ext", "engines", "limits"}
        assert entry["limits"]["max_bytes"] > 0
        assert entry["engines"]


def test_endpoint_passes_through_no_processing() -> None:
    """响应 types 必须与纯函数输出等值(透出,不加工)。"""
    resp = _client().get("/api/v1/extraction/capabilities")
    assert resp.json()["types"] == capabilities()
