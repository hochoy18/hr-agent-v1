"""#39 票③④链侧接线钉测:jd_prepare 写 draft / jd_confirm 回传后写 confirmed /
_save_job_description meta 副本 / _persist_job_requirement 失败不中断链。

节点纯交互面:service/db 全 stub,不出网不落真库(库面纪律由
test_job_requirement_service 单独钉)。
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from app.agent.nodes import jd as jd_nodes
from app.schemas.agent import AgentStep


class StubService:
    """最小 AgentService 替身:只钉节点用到的面 + 写点记录。"""

    def __init__(self, parse_result=None, db: Any = None) -> None:
        self.parse_result = parse_result
        self.db = db
        self.writes: List[Dict[str, Any]] = []
        self.tool_registry = SimpleNamespace(get=lambda key: SimpleNamespace(name=key))

    async def _parse_requirements_result(self, text, conversation_id=None, memory_context=""):
        return self.parse_result

    def _planning_step(self, tool, detail):
        return AgentStep(id="plan", title="规划", status="completed", detail=detail)

    def _brief_requirements(self, parsed):
        return "摘要"

    def _field_label(self, field):
        return field

    async def _persist_job_requirement(self, conversation_id, fields, **kwargs):
        self.writes.append({"conversation_id": conversation_id, "fields": fields, **kwargs})
        return len(self.writes)


def make_result(**overrides):
    base = dict(
        fields={
            "job_title": "JAVA开发工程师", "department": None, "location": "北京",
            "salary": "15-20K", "experience": "3-5年", "education": "本科", "job_type": "全职",
            "skills": ["Java", "Spring"],
            "skills_detail": [{"name": "Java", "required": True}, {"name": "Spring", "required": False}],
            "benefits": ["五险一金"], "additional_requirements": None,
            "min_degree": "本科", "min_years": 3,
            "weights": {"skills": 40, "experience": 25, "education": 20, "additional": 15},
        },
        missing=[],
        channel="strict",
        degraded=False,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def make_config(service: StubService, thread_id: str = None, uid: uuid.UUID = None) -> Dict[str, Any]:
    configurable: Dict[str, Any] = {"agent_service": service, "user_id": uid or uuid.uuid4()}
    if thread_id:
        configurable["thread_id"] = thread_id
    return {"configurable": configurable}


class TestJdPrepareDraftWrite:
    @pytest.mark.asyncio
    async def test_draft_persisted_after_parse(self) -> None:
        service = StubService(make_result())
        uid = uuid.uuid4()
        state = {"user_message": "招JAVA", "conversation_id": "conv-x", "memory_context": ""}
        out = await jd_nodes.jd_prepare(state, make_config(service, uid=uid))
        assert out["parsed_requirements"]["skills_detail"][0]["required"] is True
        assert service.writes == [{
            "conversation_id": "conv-x",
            "fields": make_result().fields,
            "status": "draft",
            "missing_fields": [],
            "channel": "strict",
            "degraded": False,
            "user_id": uid,  # 取自 configurable,非 state
        }]

    @pytest.mark.asyncio
    async def test_draft_records_missing_and_degraded_channel(self) -> None:
        """缺必填 + 兜底通道的解析结果,写点要原样记账(下游看得到置信度)。"""
        service = StubService(make_result(missing=["salary"], channel="json_object", degraded=True))
        state = {"user_message": "招JAVA", "conversation_id": "conv-x"}
        await jd_nodes.jd_prepare(state, make_config(service))
        write = service.writes[0]
        assert write["missing_fields"] == ["salary"]
        assert (write["channel"], write["degraded"]) == ("json_object", True)

    @pytest.mark.asyncio
    async def test_draft_skipped_when_already_confirmed(self) -> None:
        """带确认信息的重入不再解析、也不再写 draft。"""
        service = StubService(make_result())
        state = {"user_message": "招JAVA", "confirmed_requirements": {"job_title": "A"}}
        out = await jd_nodes.jd_prepare(state, make_config(service))
        assert out == {} and service.writes == []


class TestJdConfirmConfirmedWrite:
    @pytest.mark.asyncio
    async def test_seeded_confirmed_persisted_on_early_return(self) -> None:
        """兼容门面第二轮:confirmed 随新消息进来(早退分支)也要落 confirmed 版本。"""
        service = StubService()
        state = {
            "user_message": "确认",
            "conversation_id": "conv-y",
            "confirmed_requirements": {"job_title": "JAVA", "skills": ["Java"], "experience": "3-5年"},
        }
        out = await jd_nodes.jd_confirm(state, make_config(service))
        assert out == {}
        assert len(service.writes) == 1
        write = service.writes[0]
        assert write["status"] == "confirmed" and write["conversation_id"] == "conv-y"
        # 入库的是归一化后 wire(不可考字符串技能升全软 + 后端推导门槛)
        assert write["fields"]["skills_detail"] == [{"name": "Java", "required": False}]
        assert write["fields"]["min_years"] == 3 and write["fields"]["min_degree"] is None  # 无 education 原值→None
        assert write["missing_fields"] == ["location", "salary", "education"]

    @pytest.mark.asyncio
    async def test_first_pass_requires_confirmation_does_not_write(self) -> None:
        service = StubService()
        state = {"user_message": "招JAVA", "jd_interrupt_payload": {"steps": [], "artifacts": []}}
        out = await jd_nodes.jd_confirm(state, make_config(service))  # 无 thread_id
        assert out["final_response"]["requires_confirmation"] is True
        assert service.writes == []  # 还没确认,不写

    @pytest.mark.asyncio
    async def test_interrupt_resume_writes_confirmed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """有 checkpointer:interrupt 返回 resume 值=回传,写 confirmed 版本一次。"""
        calls: List[Any] = []

        def fake_interrupt(payload):
            calls.append(payload)
            return {"job_title": "JAVA", "skills": [{"name": "Java", "required": True}]}

        monkeypatch.setattr(jd_nodes, "interrupt", fake_interrupt)
        service = StubService()
        state = {"user_message": "招JAVA", "conversation_id": "conv-z", "jd_interrupt_payload": {}}
        out = await jd_nodes.jd_confirm(state, make_config(service, thread_id="t-1"))
        assert out["confirmed_requirements"]["job_title"] == "JAVA"
        assert calls == [{}]  # payload 透传 interrupt
        assert service.writes[0]["status"] == "confirmed"
        assert service.writes[0]["fields"]["skills_detail"] == [{"name": "Java", "required": True}]

    @pytest.mark.asyncio
    async def test_empty_resume_not_written(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(jd_nodes, "interrupt", lambda payload: None)
        service = StubService()
        state = {"user_message": "x", "conversation_id": "c", "jd_interrupt_payload": {}}
        out = await jd_nodes.jd_confirm(state, make_config(service, thread_id="t-2"))
        assert out == {"confirmed_requirements": {}}
        assert service.writes == []  # 空回传不造 confirmed 版本


class TestPersistHelperGuards:
    def _stub(self, db):
        from app.services.agent_service import AgentService

        svc = object.__new__(AgentService)
        svc.db = db
        return svc

    @pytest.mark.asyncio
    async def test_no_db_or_no_conv_skips(self) -> None:
        svc = self._stub(db=None)
        assert await svc._persist_job_requirement("c", {}, status="draft") is None
        svc2 = self._stub(db=object())
        assert await svc2._persist_job_requirement(None, {}, status="draft") is None

    @pytest.mark.asyncio
    async def test_persistence_failure_never_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.services.job_requirement_service as jr_svc

        class Boom:
            def __init__(self, db) -> None:
                pass

            async def append_version(self, *a, **k):
                raise RuntimeError("db down")

        monkeypatch.setattr(jr_svc, "JobRequirementService", Boom)
        svc = self._stub(db=object())
        assert await svc._persist_job_requirement("c", {"job_title": "A"}, status="draft") is None

    @pytest.mark.asyncio
    async def test_illegal_status_skips(self) -> None:
        svc = self._stub(db=object())
        assert await svc._persist_job_requirement("c", {}, status="final") is None

    @pytest.mark.asyncio
    async def test_happy_path_returns_version(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.services.job_requirement_service as jr_svc

        captured: Dict[str, Any] = {}

        class Recorder:
            def __init__(self, db) -> None:
                pass

            async def append_version(self, conversation_id, fields, **kwargs):
                captured.update({"conversation_id": conversation_id, "kwargs": kwargs})
                return SimpleNamespace(version=7)

        monkeypatch.setattr(jr_svc, "JobRequirementService", Recorder)
        svc = self._stub(db=object())
        version = await svc._persist_job_requirement(
            "c9", {"job_title": "A"}, status="confirmed", missing_fields=["salary"],
            channel="strict", degraded=True, user_id="u1", source="rest",
        )
        assert version == 7
        from app.models.job_requirement import JobRequirementSource, JobRequirementStatus

        assert captured["kwargs"]["status"] is JobRequirementStatus.CONFIRMED
        assert captured["kwargs"]["source"] is JobRequirementSource.REST
        assert captured["kwargs"]["missing_fields"] == ["salary"]


class TestRemoteJdMetaCopy:
    @pytest.mark.asyncio
    async def test_save_job_description_mints_requirement_copy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ADR-0007 双写:存 remote JD 时 meta_data.job_requirement=归一化字段副本。"""
        import app.agent.chains.resources as res_mod
        from app.schemas.job_description import JobDescriptionCreate

        captured: List[Any] = []

        class RecorderService:
            def __init__(self, db) -> None:
                pass

            async def create_job_description(self, jd_data, user_id):
                captured.append(jd_data)
                return jd_data

        monkeypatch.setattr(res_mod, "JobDescriptionService", RecorderService)
        svc = object.__new__(res_mod._AgentServiceResourcesMixin)
        svc.db = object()
        parsed = make_result().fields
        await svc._save_job_description("JD 正文", parsed, "原始需求", uuid.uuid4(), "conv-m")
        jd_data = captured[0]
        assert isinstance(jd_data, JobDescriptionCreate)
        assert jd_data.meta_data["job_requirement"] == parsed
        assert jd_data.meta_data["job_requirement"]["skills_detail"][0]["required"] is True
        assert jd_data.skills == ["Java", "Spring"]  # 远端契约:skills 仍是字符串数组(兼容一版)
