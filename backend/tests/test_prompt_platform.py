"""registry 共用边界单测(Issue #19):platform 的 client 构造、形状归一、名字闸门。

全程不触网:facade/构建以 monkeypatch 替身;形状用例按 SDK 5.3.0 实测读回结构
(ChatPromptClient.prompt 条目带 "type":"message" 多余键、placeholder 条目)书写。
"""
from __future__ import annotations

import pytest

from app.core.config import settings
from app.prompts import platform
from app.prompts.catalog import PROMPTS


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """门面视为未启用(走自建路径)、单例归零:与真实 .env/服务零耦合。"""
    import app.core.observability as obs

    monkeypatch.setattr(obs, "get_client", lambda: None)
    platform.reset_client()
    yield
    platform.reset_client()


class TestGetClient:
    def test_reuses_observability_facade_client(self, monkeypatch):
        """trace 门面已启用 → 复用同一实例,不另建。"""
        sentinel = object()
        import app.core.observability as obs

        monkeypatch.setattr(obs, "get_client", lambda: sentinel)
        assert platform.get_client() is sentinel

    def test_built_once_and_cached(self, monkeypatch):
        built: list = []

        class Fake:
            def __init__(self, **kwargs):
                built.append(kwargs)

        import langfuse

        monkeypatch.setattr(langfuse, "Langfuse", Fake)
        monkeypatch.setattr(settings, "LANGFUSE_PUBLIC_KEY", "pk", raising=False)
        monkeypatch.setattr(settings, "LANGFUSE_SECRET_KEY", "sk", raising=False)
        monkeypatch.setattr(settings, "LANGFUSE_BASE_URL", "https://example.invalid", raising=False)
        first = platform.get_client()
        second = platform.get_client()
        assert first is second and len(built) == 1
        assert built[0]["public_key"] == "pk" and built[0]["base_url"] == "https://example.invalid"
        platform.reset_client()
        platform.get_client()
        assert len(built) == 2  # reset 后重建

    def test_missing_config_raises_naming_keys(self, monkeypatch):
        """配置缺失显性抛错并点名缺哪项(loader 边界会按回退纪律吞掉,sync 直接炸)。"""
        monkeypatch.setattr(settings, "LANGFUSE_PUBLIC_KEY", "", raising=False)
        monkeypatch.setattr(settings, "LANGFUSE_SECRET_KEY", "", raising=False)
        monkeypatch.setattr(settings, "LANGFUSE_BASE_URL", "", raising=False)
        with pytest.raises(RuntimeError, match="LANGFUSE_PUBLIC_KEY.*LANGFUSE_SECRET_KEY.*LANGFUSE_BASE_URL"):
            platform.get_client()


class TestNormalizePromptPayload:
    def test_text_passthrough(self):
        assert platform.normalize_prompt_payload("片段 {{slot}}") == "片段 {{slot}}"

    def test_message_entries_canonicalized(self):
        """SDK 读回的 "type":"message" 多余键必须剔除(否则 template_sha256 假漂移)。"""
        assert platform.normalize_prompt_payload([
            {"type": "message", "role": "system", "content": "s"},
            {"role": "user", "content": "u", "extra": 1},
        ]) == [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]

    def test_placeholder_entries_kept_raw(self):
        """placeholder 是 catalog 形状表达不了的结构:原样保留,交给守卫/一致性门报异常。"""
        payload = [{"type": "placeholder", "name": "slot1"}, {"type": "message", "role": "user", "content": "x"}]
        assert platform.normalize_prompt_payload(payload) == [
            {"type": "placeholder", "name": "slot1"},
            {"role": "user", "content": "x"},
        ]

    def test_idempotent(self):
        once = platform.normalize_prompt_payload([{"type": "message", "role": "system", "content": "s"}])
        assert platform.normalize_prompt_payload(once) == once

    def test_bad_shapes_raise_typeerror(self):
        for bad in ({"role": "system"}, 42, [42], [["role", "content"]]):
            with pytest.raises(TypeError):
                platform.normalize_prompt_payload(bad)


class TestPromptWireType:
    def test_list_is_chat_str_is_text(self):
        assert platform.prompt_wire_type([{"role": "system", "content": "s"}]) == "chat"
        assert platform.prompt_wire_type("text") == "text"


class TestValidatePromptName:
    def test_catalog_roster_all_legal(self):
        """35 个点分名(ADR 0004 实测服务端合法)必须全过闸门——校验绝不能反过来拦自家名册。"""
        for name in PROMPTS:
            platform.validate_prompt_name(name)

    @pytest.mark.parametrize("bad", [
        "",
        "pipe|name",
        "html<style",
        "html>style",
        "/leading",
        "trailing/",
        "new",
        "metrics",
        "prompt-detail",
        "METRICS",  # 保留名大小写不敏感
    ])
    def test_illegal_names_rejected(self, bad):
        with pytest.raises(ValueError):
            platform.validate_prompt_name(bad)

    def test_non_str_rejected(self):
        with pytest.raises(ValueError):
            platform.validate_prompt_name(None)  # type: ignore[arg-type]


class TestIsPromptNotFound:
    def test_status_code_404_duck_typed(self):
        class E404(Exception):
            status_code = 404

        class E500(Exception):
            status_code = 500

        assert platform.is_prompt_not_found(E404())
        assert not platform.is_prompt_not_found(E500())
        assert not platform.is_prompt_not_found(ConnectionError("down"))

    def test_real_sdk_not_found_error_recognized(self):
        from langfuse.api.commons.errors.not_found_error import NotFoundError

        assert platform.is_prompt_not_found(NotFoundError(body={"message": "Prompt not found in project."}))


class TestGetPromptRaw:
    def test_always_bypasses_sdk_cache(self):
        """AC1 的边界钉法之一:共用读取姿势必须带 cache_ttl_seconds=0。"""
        seen: dict = {}

        class FakeClient:
            def get_prompt(self, name, **kwargs):
                seen["name"] = name
                seen.update(kwargs)
                return object()

        platform.get_prompt_raw(FakeClient(), "global.system", label="production")
        assert seen == {"name": "global.system", "version": None, "label": "production", "cache_ttl_seconds": 0}
        platform.get_prompt_raw(FakeClient(), "global.system", version=3)
        assert seen["version"] == 3 and seen["label"] is None and seen["cache_ttl_seconds"] == 0

    def test_version_and_label_mutually_exclusive(self):
        class Never:
            def get_prompt(self, *a, **k):  # pragma: no cover
                raise AssertionError("must not reach client")

        with pytest.raises(ValueError, match="二选一"):
            platform.get_prompt_raw(Never(), "x.y", version=1, label="production")
