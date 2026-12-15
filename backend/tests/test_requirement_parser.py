"""JD 解析统一 #38:RequirementParser 单测(mock 出口,不出网)。

钉的面(Issue #38 验收条逐一对应):
    - **传输切票⓪**:strict 通道经 `LLMClient.complete_json(RequirementDraft)`,
      RequirementDraft 恰好 10 键全 required(CONTEXT.md「招聘需求」契约冻结)、
      temperature=0、extra `enable_thinking=false`、prompt 字节与宿主 builder 一致;
    - **失败语义(已裁)**:形状错误→带字段级错误清单**重试 1 次**→硬失败
      (空字段+degraded,**不正则抢救**);非形状传输错误不重试直接硬失败;
      端点拒收 json_schema(400)→自动切降级通道(legacy);
    - **非法输出三类**:非 JSON(legacy 走正则兜底=兜底命中)/键集不符(strict 抛
      shape→重试→硬失败)/域外值原样透传(归一化不强行归桶);
    - **临时 env 开关**:JD_PARSE_REQUIREMENTS_CHANNEL=strict|legacy,默认 strict;
      TEMPERATURE/ENABLE_THINKING 为 A/B 两极入口;
    - **唯一实现随迁**:normalize/fallback/missing 的模块函数即事实源,mixin
      `_normalize_requirements/_fallback_parse/_missing_required_fields` 删除,
      `_safe_json_loads/_clean_optional_value/_format_memory_for_prompt` 留薄委托。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pytest

import app.services.requirement_parser as rp_mod
from app.services.llm.client import (
    LLMClient,
    LLMShapeError,
    LLMTimeout,
    LLMUnavailable,
)
from app.services.requirement_parser import (
    NORMALIZED_FIELDS,
    REQUIREMENT_FIELDS,
    RequirementDraft,
    RequirementParseResult,
    RequirementParser,
    SkillRequirement,
    clean_optional_value,
    fallback_parse,
    get_default_parser,
    missing_required_fields,
    normalize_requirements,
    safe_json_loads,
)

TEXT = (
    "帮我们招一个JAVA开发工程师,3-5年经验,base北京,薪资15-20K,本科,全职,"
    "要求会Java和Spring Boot,五险一金"
)
MEM = "上一轮:用户提到岗位暂名后端开发。"


def make_draft(**overrides: Any) -> RequirementDraft:
    base: Dict[str, Any] = dict(
        job_title="JAVA开发工程师",
        department="",
        location="北京",
        salary="15-20K",
        experience="3-5年",
        education="本科",
        job_type="全职",
        # #39 票①:skills 对象形(键数不变,值形状升硬/软标记)
        skills=[{"name": "Java", "required": True}, {"name": "Spring", "required": False}],
        benefits=["五险一金"],
        additional_requirements="",
    )
    base.update(overrides)
    return RequirementDraft(**base)


class FakeLLMClient:
    """假 LLMClient:按 outcomes 依次返回 draft / 抛异常,记录完整调用。"""

    def __init__(self, outcomes: List[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls: List[Dict[str, Any]] = []

    async def complete_json(
        self,
        messages: List[Dict[str, Any]],
        **kwargs: Any,
    ) -> RequirementDraft:
        assert len(self.calls) < len(self.outcomes), "出口调用超出预设结果"
        self.calls.append({"messages": [dict(m) for m in messages], "kwargs": kwargs})
        outcome = self.outcomes[len(self.calls) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeLegacyService:
    """假 LLMService:按 responses 依次返回文本 / 抛异常,记录 prompt。"""

    def __init__(self, responses: List[Any]) -> None:
        self.responses = list(responses)
        self.prompts: List[str] = []

    async def generate_response(self, prompt: str) -> str:
        assert len(self.prompts) < len(self.responses), "legacy 调用超出预设结果"
        self.prompts.append(prompt)
        outcome = self.responses[len(self.prompts) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def shape_error(raw: str = "{bad json", **err: Any) -> LLMShapeError:
    errors = [err or {"field": "education", "type": "string_type", "message": "Input should be a valid string"}]
    return LLMShapeError("结构化输出形状校验失败(1 处)", errors=errors, raw=raw)


# ---------------------------------------------------------------------------
# A. RequirementDraft:10 键 strict schema(CONTEXT.md 契约冻结)
# ---------------------------------------------------------------------------


class TestRequirementDraftSchema:
    def test_ten_key_contract(self) -> None:
        assert list(RequirementDraft.model_fields) == REQUIREMENT_FIELDS

    def test_strict_payload(self) -> None:
        payload = LLMClient._strict_json_schema(RequirementDraft, "requirement_draft")
        assert payload["type"] == "json_schema"
        assert payload["json_schema"]["strict"] is True
        schema = payload["json_schema"]["schema"]
        assert set(schema["required"]) == set(REQUIREMENT_FIELDS)
        assert schema["additionalProperties"] is False
        # token-plan strict 要求顶层 description——由模型 docstring 供给(探针 P1 前提)
        assert schema.get("description")

    def test_list_fields_typed(self) -> None:
        # #38 活体修正:nullable strict(token-plan 实测支持 anyOf null,P5 探针)——
        # 值域含 null,键仍全 required(缺 key 即 shape error 走重试)。
        # #39 票①预期差异:skills 值形状 List[str] → List[SkillRequirement]
        # (模型只判硬/软;weights/min_degree/min_years 不在 schema,后端产)。
        assert RequirementDraft.model_fields["skills"].annotation == Optional[List[SkillRequirement]]
        assert RequirementDraft.model_fields["benefits"].annotation == Optional[List[str]]
        for name in REQUIREMENT_FIELDS:
            assert name in RequirementDraft.model_fields
            assert RequirementDraft.model_fields[name].is_required(), name

    def test_null_values_valid(self) -> None:
        draft = RequirementDraft.model_validate(
            {k: (None if k not in {"skills", "benefits"} else None) for k in REQUIREMENT_FIELDS}
        )
        dumped = draft.model_dump()
        assert set(dumped) == set(REQUIREMENT_FIELDS)
        assert all(dumped[k] is None for k in REQUIREMENT_FIELDS)
        # schema 形状:anyOf 联合含 null(P5 前提)
        schema = RequirementDraft.model_json_schema()
        salary = schema["properties"]["salary"]
        types = {clause.get("type") for clause in salary.get("anyOf", [])}
        assert types == {"string", "null"}


# ---------------------------------------------------------------------------
# B. strict 通道:成功 / 重试 1 次 / 硬失败 / 端点拒收切换
# ---------------------------------------------------------------------------


class TestStrictChannel:
    @pytest.mark.asyncio
    async def test_success_normalizes_and_no_degrade(self) -> None:
        client = FakeLLMClient([make_draft()])
        parser = RequirementParser(llm_client=client)
        result = await parser.parse(TEXT, None)
        assert isinstance(result, RequirementParseResult)
        assert result.channel == "strict"
        assert result.degraded is False
        assert result.fallback_hit is False
        assert result.attempts == 1
        assert result.error is None
        # 归一化:schema 值域含 null(活体修正,见 prompt-inventory 第六节),native
        # null 直落 None;""/[]→None 映射仅作兜底保留;#39 后键集=旧10+扩展4。
        assert list(result.fields) == NORMALIZED_FIELDS
        assert result.fields["job_title"] == "JAVA开发工程师"
        assert result.fields["department"] is None
        assert result.fields["additional_requirements"] is None
        assert result.fields["skills"] == ["Java", "Spring"]  # 旧键=名字数组(兼容一版)
        assert result.missing == []

    @pytest.mark.asyncio
    async def test_call_payload_contract(self) -> None:
        client = FakeLLMClient([make_draft()])
        parser = RequirementParser(llm_client=client)
        await parser.parse(TEXT, "conv-1", MEM)
        call = client.calls[0]
        kwargs = call["kwargs"]
        assert kwargs["schema"] is RequirementDraft
        assert kwargs["name"] == "requirement_draft"
        assert kwargs["temperature"] == 0.0
        assert kwargs["max_tokens"] == 2000  # 对齐旧 LLMService 显式值
        assert kwargs["extra"] == {"enable_thinking": False}
        messages = call["messages"]
        assert [m["role"] for m in messages] == ["user"]
        from app.prompts.fragments import format_memory_for_prompt
        from app.prompts.resources import build_jd_parse_requirements_prompt

        assert messages[0]["content"] == build_jd_parse_requirements_prompt(
            format_memory_for_prompt(MEM), TEXT
        )

    @pytest.mark.asyncio
    async def test_shape_error_retries_once_with_field_errors(self) -> None:
        client = FakeLLMClient([shape_error(raw='{"job_title": 1}'), make_draft()])
        parser = RequirementParser(llm_client=client)
        result = await parser.parse(TEXT, None)
        assert len(client.calls) == 2
        assert result.degraded is False
        assert result.fallback_hit is False
        assert result.attempts == 2
        retry = client.calls[1]["messages"]
        assert [m["role"] for m in retry] == ["user", "assistant", "user"]
        assert retry[1]["content"] == '{"job_title": 1}'
        # 修复指令必须带字段级错误清单(票载「带字段级错误清单重试 1 次」)
        assert "education" in retry[2]["content"]
        assert "10 个键" in retry[2]["content"]
        # code-review 钉测:修复指令与 null 契约同向,不得回退「输出空字符串/空数组」
        # (该形状是活体 8 例判负根因,评审两轴同点——此处防再犯)
        assert "输出 null" in retry[2]["content"]
        assert "空字符串" not in retry[2]["content"].replace("不得输出空字符串", "")

    @pytest.mark.asyncio
    async def test_shape_retry_exhausted_hard_fail_no_rescue(self) -> None:
        """非法输出·键集不符:重试 1 次仍败=硬失败,正则绝不抢救(已裁)。"""
        client = FakeLLMClient([shape_error(), shape_error()])
        parser = RequirementParser(llm_client=client)
        result = await parser.parse(TEXT, None)
        assert len(client.calls) == 2
        assert result.channel == "strict"
        assert result.degraded is True
        assert result.fallback_hit is False
        assert result.fields["job_title"] is None  # TEXT 明明可正则提取——不许抢救
        assert result.fields["skills"] == []
        assert result.missing == ["job_title", "location", "salary", "experience", "education"]
        assert result.error

    @pytest.mark.asyncio
    async def test_transport_error_hard_fail_without_shape_retry(self) -> None:
        """非形状错误不占用形状重试:直连不可达即无输出原文,硬失败无抢救。"""
        client = FakeLLMClient([LLMTimeout("LLM 请求超时")])
        parser = RequirementParser(llm_client=client)
        result = await parser.parse(TEXT, None)
        assert len(client.calls) == 1
        assert result.degraded is True
        assert result.fallback_hit is False
        assert isinstance(result.error, str) and "超时" in result.error

    @pytest.mark.asyncio
    async def test_endpoint_rejects_json_schema_falls_to_legacy(self) -> None:
        """端点不支持 json_schema strict → 自动切降级通道(正则兜底随之可用)。"""
        client = FakeLLMClient(
            [LLMUnavailable("LLM 请求被拒(400): response_format json_schema unsupported")]
        )
        legacy = FakeLegacyService([json.dumps(make_draft().model_dump(), ensure_ascii=False)])
        parser = RequirementParser(llm_client=client, llm_service=legacy)
        result = await parser.parse(TEXT, None)
        assert result.channel == "legacy"
        assert result.degraded is True  # 降级通道启用必须留痕
        assert result.fallback_hit is False
        assert result.fields["job_title"] == "JAVA开发工程师"
        assert legacy.prompts == [client.calls[0]["messages"][0]["content"]]

    def test_strict_unsupported_detector(self) -> None:
        assert rp_mod._is_strict_unsupported(
            LLMUnavailable("LLM 请求被拒(400): 'response_format' not supported")
        )
        assert not rp_mod._is_strict_unsupported(LLMUnavailable("LLM 服务异常(503): busy"))
        assert not rp_mod._is_strict_unsupported(LLMTimeout("x"))
        assert not rp_mod._is_strict_unsupported(
            LLMUnavailable("LLM 请求被拒(401): invalid api key")
        )


# ---------------------------------------------------------------------------
# C. env 开关与 A/B 两极
# ---------------------------------------------------------------------------


class TestChannelSwitch:
    def test_default_channel_is_strict(self) -> None:
        assert rp_mod.settings.JD_PARSE_REQUIREMENTS_CHANNEL == "strict"

    @pytest.mark.asyncio
    async def test_env_legacy_uses_llm_service(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(rp_mod.settings, "JD_PARSE_REQUIREMENTS_CHANNEL", "legacy")
        client = FakeLLMClient([make_draft()])
        legacy = FakeLegacyService([json.dumps(make_draft().model_dump(), ensure_ascii=False)])
        parser = RequirementParser(llm_client=client, llm_service=legacy)
        result = await parser.parse(TEXT, None)
        assert result.channel == "legacy"
        assert client.calls == []
        assert result.fallback_hit is False
        assert result.degraded is False  # 显式回旧通道≠degraded;degraded 只标降级启用点

    @pytest.mark.asyncio
    async def test_env_temperature_and_thinking_ab_poles(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(rp_mod.settings, "JD_PARSE_TEMPERATURE", 0.7)
        monkeypatch.setattr(rp_mod.settings, "JD_PARSE_ENABLE_THINKING", True)
        client = FakeLLMClient([make_draft()])
        parser = RequirementParser(llm_client=client)
        await parser.parse(TEXT, None)
        kwargs = client.calls[0]["kwargs"]
        assert kwargs["temperature"] == 0.7
        assert kwargs["extra"] == {"enable_thinking": True}

    @pytest.mark.asyncio
    async def test_constructor_overrides_beat_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(rp_mod.settings, "JD_PARSE_REQUIREMENTS_CHANNEL", "legacy")
        client = FakeLLMClient([make_draft()])
        parser = RequirementParser(llm_client=client, channel="strict")
        result = await parser.parse(TEXT, None)
        assert result.channel == "strict"


# ---------------------------------------------------------------------------
# D. legacy(降级)通道:兜底解析只在这里活着
# ---------------------------------------------------------------------------


class TestLegacyChannel:
    @pytest.mark.asyncio
    async def test_success_with_fenced_json(self) -> None:
        raw = "```json\n" + json.dumps(make_draft().model_dump(), ensure_ascii=False) + "\n```"
        legacy = FakeLegacyService([raw])
        parser = RequirementParser(llm_service=legacy, channel="legacy")
        result = await parser.parse(TEXT, None)
        assert result.channel == "legacy"
        assert result.raw == raw  # 清洗前原文供评测格式纪律线
        assert result.fallback_hit is False
        assert result.degraded is False
        assert result.fields["job_title"] == "JAVA开发工程师"

    @pytest.mark.asyncio
    async def test_non_json_hits_regex_fallback(self) -> None:
        """非法输出·非 JSON:仅降级通道允许正则抢救,并标兜底命中(评测判负线)。"""
        legacy = FakeLegacyService(["抱歉,我无法解析这段需求。"])
        parser = RequirementParser(llm_service=legacy, channel="legacy")
        result = await parser.parse(TEXT, None)
        assert result.channel == "legacy"
        assert result.fallback_hit is True
        assert result.degraded is True
        assert (result.fields["job_title"] or "").endswith("JAVA开发工程师")  # 正则提取得到(贪婪前缀为原行为)
        assert result.fields["skills"] == ["Java", "Spring"]
        assert result.raw == "抱歉,我无法解析这段需求。"

    @pytest.mark.asyncio
    async def test_service_exception_falls_back(self) -> None:
        legacy = FakeLegacyService([RuntimeError("403 PermissionDenied")])
        parser = RequirementParser(llm_service=legacy, channel="legacy")
        result = await parser.parse(TEXT, None)
        assert result.fallback_hit is True
        assert result.degraded is True
        assert result.error and "403" in result.error

    @pytest.mark.asyncio
    async def test_memory_context_reaches_prompt(self) -> None:
        from app.prompts.fragments import format_memory_for_prompt
        from app.prompts.resources import build_jd_parse_requirements_prompt

        legacy = FakeLegacyService(["{}"])
        parser = RequirementParser(llm_service=legacy, channel="legacy")
        await parser.parse(TEXT, None, MEM)
        assert legacy.prompts[0] == build_jd_parse_requirements_prompt(
            format_memory_for_prompt(MEM), TEXT
        )


# ---------------------------------------------------------------------------
# E. 随迁纯函数:唯一实现的行为快照
# ---------------------------------------------------------------------------


class TestMigratedFunctions:
    def test_safe_json_loads(self) -> None:
        assert safe_json_loads('{"a": 1}') == {"a": 1}
        assert safe_json_loads('```json\n{"a": 1}\n```') == {"a": 1}
        assert safe_json_loads('结论如下: {"a": 1} 以上') == {"a": 1}
        assert safe_json_loads("非 JSON") == {}
        assert safe_json_loads("[1, 2]") == {}  # 只收 dict

    def test_clean_optional_value(self) -> None:
        for junk in [None, "", "  ", "none", "NULL", "n/a", "NA", "无", "暂无", "未提及", "未说明", "未知"]:
            assert clean_optional_value(junk) is None, junk
        assert clean_optional_value("面议") == "面议"
        assert clean_optional_value(" 深圳 ") == "深圳"

    def test_normalize_string_lists_split(self) -> None:
        out = normalize_requirements(
            {"job_title": "Java工程师", "skills": "React, Vue、Python", "benefits": "五险一金,年假"},
            TEXT,
        )
        assert out["skills"] == ["React", "Vue", "Python"]
        assert out["benefits"] == ["五险一金", "年假"]

    def test_normalize_out_of_domain_passthrough(self) -> None:
        """域外值原样透传(CONTEXT.md「归一化」:不强行归桶)。"""
        out = normalize_requirements(
            {"education": "初中", "salary": "面议", "experience": "会就行", "job_type": "外包"},
            TEXT,
        )
        assert out["education"] == "初中"
        assert out["salary"] == "面议"
        assert out["experience"] == "会就行"
        assert out["job_type"] == "外包"

    def test_normalize_completes_ten_keys(self) -> None:
        out = normalize_requirements({"job_title": "A"}, TEXT)
        assert list(out) == NORMALIZED_FIELDS
        assert out["skills"] == [] and out["benefits"] == []

    def test_normalize_null_values_pass_through(self) -> None:
        """#38 活体修正:native nullable——draft 值 None 原样落 None(skills/benefits 落 [])。"""
        out = normalize_requirements({k: None for k in REQUIREMENT_FIELDS}, TEXT)
        assert out["job_title"] is None and out["salary"] is None
        assert out["skills"] == [] and out["benefits"] == []
        assert missing_required_fields(out) == [
            "job_title", "location", "salary", "experience", "education",
        ]

    def test_normalize_none_word_gate(self) -> None:
        """#38 活体闸门:纯否定句不落 benefits/additional_requirements,实义值不误伤。"""
        out = normalize_requirements(
            {
                "benefits": ["五险一金", "暂无额外福利"],
                "skills": ["无其他要求", "Java"],
                "additional_requirements": "暂无",
                "job_title": "客服",
            },
            TEXT,
        )
        assert out["benefits"] == ["五险一金"]
        assert out["skills"] == ["Java"]
        assert out["additional_requirements"] is None
        # 实义值不整句命中「无」前缀——「无线技术」类必须保留
        out2 = normalize_requirements({"benefits": ["无线充电补贴"]}, TEXT)
        assert out2["benefits"] == ["无线充电补贴"]

    def test_missing_required_fields(self) -> None:
        parsed = {"job_title": "A", "location": "", "salary": None, "experience": "3-5年", "education": "本科"}
        assert missing_required_fields(parsed) == ["location", "salary"]
        # skills 为空不触发必填(必填五字段口径)
        assert "skills" not in missing_required_fields(normalize_requirements({}, TEXT))
        assert missing_required_fields(normalize_requirements({}, TEXT)) == [
            "job_title", "location", "salary", "experience", "education",
        ]

    def test_fallback_parse_structure(self) -> None:
        out = fallback_parse(TEXT)
        assert list(out) == NORMALIZED_FIELDS
        assert out["job_title"] == "帮我们招一个JAVA开发工程师"  # 贪婪前缀,随迁前后行为一致
        assert out["experience"] == "3-5年"
        assert out["location"] == "北京"
        assert out["education"] == "本科"
        assert out["job_type"] == "全职"
        assert out["skills"] == ["Java", "Spring"]

    def test_fallback_parse_empty(self) -> None:
        out = fallback_parse("你好")
        assert out["job_title"] is None
        assert out["skills"] == []
        assert missing_required_fields(out) == [
            "job_title", "location", "salary", "experience", "education",
        ]


# ---------------------------------------------------------------------------
# F. 接线收口:mixin 委托/删除 + 单例
# ---------------------------------------------------------------------------


class TestWiring:
    def test_mixin_delegates_and_retires(self) -> None:
        from app.services.agent_service import AgentService

        svc = object.__new__(AgentService)
        # 留 mixin 的三件套=薄委托,行为与模块实现全等
        assert svc._safe_json_loads('{"a": 1}') == {"a": 1}
        assert svc._clean_optional_value("无") is None
        from app.prompts.fragments import format_memory_for_prompt

        assert svc._format_memory_for_prompt(MEM) == format_memory_for_prompt(MEM)
        assert svc._format_memory_for_prompt("") == ""
        # 随迁三件从 mixin 退场(唯一实现进 requirement_parser,防回流)
        for gone in ("_normalize_requirements", "_fallback_parse", "_missing_required_fields"):
            assert not hasattr(svc, gone), gone

    def test_default_parser_singleton(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(rp_mod, "_DEFAULT_PARSER", None)
        first = get_default_parser()
        assert first is get_default_parser()
        assert isinstance(first, RequirementParser)
        rp_mod.reset_default_parser()
        assert rp_mod._DEFAULT_PARSER is None
