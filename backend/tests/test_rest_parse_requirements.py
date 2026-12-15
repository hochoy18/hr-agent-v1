"""#39 票④REST 侧钉测:/parse-requirements 响应扩展键透出 + draft 资产化(记账层不 500)。"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, Dict

import pytest

from app.api.v1.endpoints.hr_workflows import _persist_parse_draft
from app.schemas.intent import RequirementParseRequest, RequirementParseResponse


def make_wire(**overrides) -> Dict[str, Any]:
    base = {
        "job_title": "JAVA开发工程师", "department": None, "location": "北京",
        "salary": "15-20K", "experience": "3-5年", "education": "本科", "job_type": "全职",
        "skills": ["Java", "Spring"],
        "skills_detail": [{"name": "Java", "required": True}, {"name": "Spring", "required": False}],
        "benefits": ["五险一金"], "additional_requirements": None,
        "min_degree": "本科", "min_years": 3,
        "weights": {"skills": 40, "experience": 25, "education": 20, "additional": 15},
    }
    base.update(overrides)
    return base


class TestResponseSchemaExtension:
    def test_new_keys_pass_through_model_dump(self) -> None:
        out = RequirementParseResponse(**make_wire(), degraded=False, missing_fields=[]).model_dump()
        assert out["skills_detail"][0] == {"name": "Java", "required": True}
        assert (out["min_degree"], out["min_years"]) == ("本科", 3)
        assert out["weights"]["skills"] == 40
        # 兼容层:旧消费方按名字数组读 skills,零改动
        assert out["skills"] == ["Java", "Spring"]

    def test_extension_keys_optional_for_old_clients(self) -> None:
        """旧形状入参(仅 10 键)仍可构造——新键 None,响应不炸。"""
        legacy = {k: v for k, v in make_wire().items()
                  if k not in ("skills_detail", "min_degree", "min_years", "weights")}
        out = RequirementParseResponse(**legacy).model_dump()
        assert out["skills_detail"] is None and out["weights"] is None


class TestPersistParseDraft:
    def _inputs(self, conversation_id="conv-r"):
        request = RequirementParseRequest(text="招JAVA", conversation_id=conversation_id)
        result = SimpleNamespace(
            fields=make_wire(), missing=["department"], channel="strict", degraded=False,
            fallback_hit=False, error=None,
        )
        return request, SimpleNamespace(id=uuid.uuid4()), result

    @pytest.mark.asyncio
    async def test_draft_appended_with_rest_source(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.services.job_requirement_service as jr_svc

        captured: Dict[str, Any] = {}

        class Recorder:
            def __init__(self, db) -> None:
                pass

            async def append_version(self, conversation_id, fields, **kwargs):
                captured.update(conversation_id=conversation_id, fields=fields, **kwargs)
                return SimpleNamespace(version=1)

        monkeypatch.setattr(jr_svc, "JobRequirementService", Recorder)
        request, user, result = self._inputs()
        await _persist_parse_draft(object(), request, result, user)
        from app.models.job_requirement import JobRequirementSource, JobRequirementStatus

        assert captured["conversation_id"] == "conv-r"
        assert captured["status"] is JobRequirementStatus.DRAFT
        assert captured["source"] is JobRequirementSource.REST
        assert captured["missing_fields"] == ["department"]
        assert captured["channel"] == "strict" and captured["degraded"] is False
        assert str(captured["user_id"]) == str(user.id)

    @pytest.mark.asyncio
    async def test_no_conversation_skips_silently(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.services.job_requirement_service as jr_svc

        def boom(*a, **k):  # 构造都不该发生
            raise AssertionError("无 conversation_id 不应触库")

        monkeypatch.setattr(jr_svc, "JobRequirementService", boom)
        request, user, result = self._inputs(conversation_id=None)
        await _persist_parse_draft(object(), request, result, user)

    @pytest.mark.asyncio
    async def test_db_failure_never_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.services.job_requirement_service as jr_svc

        class Boom:
            def __init__(self, db) -> None:
                pass

            async def append_version(self, *a, **k):
                raise RuntimeError("db down")

        monkeypatch.setattr(jr_svc, "JobRequirementService", Boom)
        request, user, result = self._inputs()
        await _persist_parse_draft(object(), request, result, user)  # 吞异常即通过

    @pytest.mark.asyncio
    async def test_none_user_still_writes_with_none_user_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """review-2 Spec(a②):current_user=None(t9 扫链打真端点的形态)不得炸穿记账层。

        有会话照常写 draft,user_id 落 None——记账留痕缺主好过整笔丢。
        """
        import app.services.job_requirement_service as jr_svc

        captured: Dict[str, Any] = {}

        class Recorder:
            def __init__(self, db) -> None:
                pass

            async def append_version(self, conversation_id, fields, **kwargs):
                captured.update(conversation_id=conversation_id, **kwargs)
                return SimpleNamespace(version=2)

        monkeypatch.setattr(jr_svc, "JobRequirementService", Recorder)
        request, _user, result = self._inputs()
        await _persist_parse_draft(object(), request, result, None)
        assert captured["conversation_id"] == "conv-r" and captured["user_id"] is None

    def test_none_db_skips_before_service(self) -> None:
        """db=None(t9 形态)在共享口即拦,service 构造都不该发生。"""
        import asyncio

        import app.services.job_requirement_service as jr_svc
        from app.services.job_requirement_service import append_version_safe

        def boom(*a, **k):
            raise AssertionError("db=None 不应构造 service")

        original = jr_svc.JobRequirementService
        jr_svc.JobRequirementService = boom  # type: ignore[misc]
        try:
            asyncio.run(append_version_safe(None, "conv-r", {}, status="draft", source="rest"))
        finally:
            jr_svc.JobRequirementService = original  # type: ignore[misc]
