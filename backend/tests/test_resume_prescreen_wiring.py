"""预筛闸门服务接线钉测(票 #40:evaluate_resume 的闸门分流/结构化 query/回填/零回退)。

全离线:`__new__` 造服务实例,桩掉 JD 获取、文件落盘、DB 行保存、wf3 调用与
confirmed 解析,**不碰 Dify、不碰远程 REST**。钉的是"接线形状":
- 否决 → 不调 wf3、存 REJECTED 行、返回 vetoed/veto_reasons/requirement_version;
- 过闸(有 confirmed)→ wf3 query == 生产 builder 的结构化渲染,且回填既有记录;
- 无 confirmed → 现状链(远程 content 覆盖)一字不变、不回填。
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

import app.services.resume_evaluation_service as mod
from app.models.resume_evaluation import ResumeStatus
from app.services.job_requirement_service import RequirementRecord
from app.services.resume_prescreen import (
    build_scoring_dimensions,
    render_scoring_dimensions_query,
)


def _fields(**overrides):
    base = {
        "job_title": "后端开发工程师",
        "skills_detail": [
            {"name": "Python", "required": True},
            {"name": "Kubernetes", "required": False},
        ],
        "min_degree": "本科",
        "min_years": 3,
        "weights": {"skills": 40, "experience": 25, "education": 20, "additional": 15},
    }
    base.update(overrides)
    return base


def _record(fields=None, version=4, conv="gen-conv"):
    return RequirementRecord(
        conversation_id=conv,
        version=version,
        status="confirmed",
        fields=fields if fields is not None else _fields(),
        missing_fields=[],
        channel="strict",
        degraded=False,
        source="agent_chain",
    )


_AI_ANSWER = {
    "evaluation_metrics": [
        {"name": "技能匹配度", "score": 35, "max": 40, "reason": "Python 精通"},
        {"name": "工作经验匹配度", "score": 20, "max": 25, "reason": "5 年后端"},
        {"name": "学历匹配度", "score": 18, "max": 20, "reason": "本科"},
        {"name": "附加要求匹配度", "score": 12, "max": 15, "reason": "有高并发"},
    ],
    "total_score": 85,
    "name": "张三",
    "position": "后端工程师",
    "workYears": "5年",
    "education": "本科",
    "age": 28,
    "sex": "男",
    "school": "上海理工大学",
}


class _FakeDify:
    def __init__(self, answer=None):
        self.calls = []
        self._answer = answer if answer is not None else json.dumps(_AI_ANSWER, ensure_ascii=False)

    async def call_workflow_sync(self, **kwargs):
        self.calls.append(kwargs)
        return {"answer": self._answer}


def _make_service(monkeypatch, *, requirement, resume_text, criteria_record=None):
    """搭一个全桩服务实例:__new__ 绕开真实 __init__(不建 DifyService 等)。"""
    svc = mod.ResumeEvaluationService.__new__(mod.ResumeEvaluationService)
    svc.db = None
    svc.llm_service = None
    svc.dify_service = _FakeDify()
    svc._backfilled_scoring_keys = set()
    async def _fake_extract(content, name):
        return resume_text

    async def _fake_extract_resume(content, name):
        # 简历线已切 extract_resume(返回带 .text 的结果对象);此处回放固定文本。
        return SimpleNamespace(text=resume_text)

    svc.resume_parser = SimpleNamespace(
        validate_file=lambda name, size: (True, ""),
        extract_text_from_file=_fake_extract,
        extract_resume=_fake_extract_resume,
        has_extracted_content=lambda text: bool(text and text.strip()),
        extraction_columns=lambda result: {
            "extraction_quality": "ok",
            "extraction_engine": "plain_text",
            "extraction_meta": {"sniffed_type": "text", "warnings": []},
        },
        get_file_info=lambda name, content: {
            "filename": name, "file_type": name.rsplit(".", 1)[-1], "file_size": len(content),
        },
    )

    saved = []

    async def _fake_get_jd(jd_id, uid):
        return SimpleNamespace(title="后端开发工程师", conversation_id="gen-conv")

    async def _fake_save_file(filename, content, user_id):
        return f"/tmp/saved/{filename}"

    async def _fake_save_result(**kwargs):
        saved.append(kwargs)
        now = datetime.now(timezone.utc)
        return SimpleNamespace(id=uuid4(), created_at=now, updated_at=now, file_path="/tmp/saved/x.pdf")

    async def _fake_fetch(jd_id):
        return criteria_record

    svc._get_job_description = _fake_get_jd
    svc._save_uploaded_file_content = _fake_save_file
    svc._save_evaluation_result = _fake_save_result
    svc._fetch_scoring_criteria_record = _fake_fetch

    async def _fake_resolve(db, jd, request_conv=None):
        return requirement

    monkeypatch.setattr(mod, "resolve_confirmed_for_jd", _fake_resolve)

    updates = []

    class _StubCriteriaService:
        def __init__(self, db=None):
            pass

        async def update_scoring_criteria(self, criteria_id, data, user_id):
            updates.append({"criteria_id": criteria_id, "data": data, "user_id": user_id})
            return SimpleNamespace(id=criteria_id)

    monkeypatch.setattr(mod, "ScoringCriteriaService", _StubCriteriaService)

    return svc, saved, updates


def _evaluate(svc, resume_text="简历正文", filename="resume.pdf", jd_id=None):
    return asyncio.run(svc.evaluate_resume(
        user_id=uuid4(),
        file_content=b"pdf-bytes",
        filename=filename,
        job_description_id=jd_id or uuid4(),
        conversation_id=uuid4(),
    ))


# ---------------------------------------------------------------- 否决流


class TestVetoPath:
    def test_degree_veto_skips_wf3_and_saves_rejected(self, monkeypatch):
        svc, saved, updates = _make_service(
            monkeypatch,
            requirement=_record(),
            resume_text="大专学历,工作 5 年,熟悉 Python。",
        )
        result = _evaluate(svc)

        assert svc.dify_service.calls == []          # 验收①:否决不调 wf3
        assert len(saved) == 1
        assert saved[0]["status"] is ResumeStatus.REJECTED
        assert result["vetoed"] is True
        assert result["total_score"] == 0.0
        assert any("本科" in r and "大专" in r for r in result["veto_reasons"])
        assert result["requirement_version"] == 4
        assert updates == []                          # 否决者不触发回填

    def test_veto_is_explainable_in_record_and_metrics(self, monkeypatch):
        svc, saved, _ = _make_service(
            monkeypatch,
            requirement=_record(),
            resume_text="大专学历,工作 2 年,只会 Vue。",
        )
        result = _evaluate(svc)

        veto = next(m for m in result["evaluation_metrics"] if "最低学历" in m["name"])
        assert veto["score"] == 0 and "大专" in veto["reason"]
        raw = json.loads(saved[0]["raw_response"])
        assert raw["prescreen_veto"]["version"] == 4
        assert {v["field"] for v in raw["prescreen_veto"]["vetoes"]} >= {"min_degree", "min_years", "skills"}
        assert raw["prescreen_veto"]["candidate_facts"]["years_max"] == 2.0

    def test_survivor_has_no_veto_keys(self, monkeypatch):
        svc, _, _ = _make_service(
            monkeypatch,
            requirement=_record(),
            resume_text="本科毕业,5 年 Python 后端经验。",
        )
        result = _evaluate(svc)
        assert "vetoed" not in result
        assert result["total_score"] == pytest.approx(85)


# ---------------------------------------------------------------- 结构化软分与回填


class TestConfirmedSurvivor:
    def test_query_is_structured_dimensions_render(self, monkeypatch):
        fields = _fields()
        svc, saved, updates = _make_service(
            monkeypatch,
            requirement=_record(fields=fields),
            resume_text="本科毕业,5 年 Python 后端经验。",
            criteria_record={"id": "sc-1", "content": "远程自由文本标准"},
        )
        result = _evaluate(svc)

        expected_query = render_scoring_dimensions_query(build_scoring_dimensions(fields))
        assert len(svc.dify_service.calls) == 1
        call = svc.dify_service.calls[0]
        assert call["workflow_type"] == 3
        assert call["query"] == expected_query        # 交付②:query 换结构化维度
        assert "技能匹配度" in call["query"]
        assert call["additional_inputs"]["jobName"] == "后端开发工程师"
        assert saved[0].get("status") in (None, ResumeStatus.PENDING) or "status" not in saved[0]
        assert result["total_score"] == pytest.approx(85)

    def test_backfill_puts_existing_record_once(self, monkeypatch):
        svc, _, updates = _make_service(
            monkeypatch,
            requirement=_record(),
            resume_text="本科毕业,5 年 Python 后端经验。",
            criteria_record={"id": "sc-9"},
        )
        jd = uuid4()
        _evaluate(svc, jd_id=jd)
        _evaluate(svc, jd_id=jd)                       # 批筛同 JD 第二份:去重不重复 PUT

        assert len(updates) == 1
        upd = updates[0]
        assert upd["criteria_id"] == "sc-9"
        payload = upd["data"].model_dump(exclude_unset=True)
        assert [d["key"] for d in payload["scoring_dimensions"]] == ["skills", "experience", "education", "additional"]
        assert payload["criteria_data"]["source"] == "job_requirements_confirmed"
        assert payload["criteria_data"]["version"] == 4
        assert payload["criteria_data"]["hard_conditions"]["min_degree"] == "本科"

    def test_backfill_skipped_without_existing_record(self, monkeypatch):
        svc, _, updates = _make_service(
            monkeypatch,
            requirement=_record(),
            resume_text="本科毕业,5 年 Python 后端经验。",
            criteria_record=None,                      # by-jd 无记录:不新建( wf2 职责)
        )
        _evaluate(svc)
        assert updates == []
        assert len(svc.dify_service.calls) == 1        # 评估链照常完成

    def test_backfill_failure_does_not_break_evaluation(self, monkeypatch):
        svc, saved, _ = _make_service(
            monkeypatch,
            requirement=_record(),
            resume_text="本科毕业,5 年 Python 后端经验。",
            criteria_record={"id": "sc-1"},
        )

        class _BoomService:
            def __init__(self, db=None):
                pass

            async def update_scoring_criteria(self, *a, **k):
                raise RuntimeError("远程失联")

        monkeypatch.setattr(mod, "ScoringCriteriaService", _BoomService)
        result = _evaluate(svc)
        assert result["total_score"] == pytest.approx(85)   # 记账故障不阻断评估
        assert len(saved) == 1


# ---------------------------------------------------------------- 零回退


class TestNoConfirmedZeroRegression:
    def test_remote_content_chain_unchanged(self, monkeypatch):
        svc, saved, updates = _make_service(
            monkeypatch,
            requirement=None,
            resume_text="大专学历,工作 2 年,只会 Vue。",   # 无 confirmed:再不达标也照评
            criteria_record={"id": "sc-1", "content": "远程评分标准正文"},
        )
        result = _evaluate(svc)

        call = svc.dify_service.calls[0]
        assert call["query"] == "远程评分标准正文"        # 覆盖链原样(T8/AC2)
        assert call["additional_inputs"]["jianli"] == "大专学历,工作 2 年,只会 Vue。"
        assert "vetoed" not in result
        assert updates == []                              # 闸门关闭 → 不回填
        assert "status" not in saved[0] or saved[0].get("status") in (None, ResumeStatus.PENDING)

    def test_default_host_when_remote_empty(self, monkeypatch):
        from app.prompts.resume import RESUME_EVALUATE_MODEL_USER

        svc, _, _ = _make_service(
            monkeypatch,
            requirement=None,
            resume_text="本科,5 年 Python。",
            criteria_record=None,
        )
        _evaluate(svc)
        assert svc.dify_service.calls[0]["query"] == RESUME_EVALUATE_MODEL_USER

    def test_total_score_rescale_untouched(self, monkeypatch):
        # 零回退钉:wf3 返回维度满分和≠100 时仍走 _normalize_total_score 折算
        answer = dict(_AI_ANSWER)
        answer["total_score"] = 110
        svc, _, _ = _make_service(
            monkeypatch, requirement=None, resume_text="本科,5 年 Python。",
        )
        svc.dify_service._answer = json.dumps(answer, ensure_ascii=False)
        result = _evaluate(svc)
        # 维度 max 合计 100 → 不折算,仅 clamp 到 100
        assert result["total_score"] == pytest.approx(100.0)

    def test_total_score_rescale_untouched_confirmed_path(self, monkeypatch):
        # 二轮审查补:rescale 零回退钉对 confirmed 幸存者分枝同样成立——
        # 两入口 query 来源不同,但评分→归一链是同一代码路径,须各自钉住
        answer = dict(_AI_ANSWER)
        answer["total_score"] = 110
        svc, _, _ = _make_service(
            monkeypatch, requirement=_record(), resume_text="本科,5 年 Python。",
        )
        svc.dify_service._answer = json.dumps(answer, ensure_ascii=False)
        result = _evaluate(svc)
        assert "vetoed" not in result                      # 幸存者路径
        assert result["total_score"] == pytest.approx(100.0)
