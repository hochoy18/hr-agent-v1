"""JD 语义扩展(#39 票①②):硬/软技能 + 后端推导门槛 + 权重默认表。

钉的面(Issue #39 交付条 ①② 逐一对应):
    - **RequirementDraft.skills → [{name, required}]**:模型只判硬/软不产权重;
      strict 载荷 **$defs 内联**(token-plan 端点对 $ref 支持存疑,票载);
    - **兼容层强制**:#38 旧 prompt(@production)吐字符串数组/逗号串 → 一律升为
      {name, required: False}——不可考数据永不冒充硬条件(CONTEXT.md「必选技能」);
    - **后端推导,模型不碰**:derive_min_degree(学历序枚举,同义词归位,「不限」/
      域外→None)、derive_min_years(区间取下界,「N年以内」是上限非门槛→None,
      上下界同现→None 不做判序抢救);
    - **权重**:后端默认表 DEFAULT_SCORING_WEIGHTS,HR 确认表单可改(未知键/负数/
      bool 忽略),模型产权重=越权,schema 里不存在该键;
    - **wire 旧 10 键并存一版**:归一化输出 = 旧 10 键(skills 仍为名字数组,旧消费
      方零改动)+ 扩展键 skills_detail/min_degree/min_years/weights(NORMALIZED_FIELDS);
    - **空骨架/兜底同形**:empty_requirements/fallback_parse 带全套扩展键;
      REPAIR 指令钉新 skills 形状。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from app.services.llm.client import LLMClient
from app.services.requirement_parser import (
    DEFAULT_SCORING_WEIGHTS,
    NORMALIZED_FIELDS,
    REQUIREMENT_FIELDS,
    RequirementDraft,
    RequirementParser,
    SkillRequirement,
    derive_min_degree,
    derive_min_years,
    empty_requirements,
    fallback_parse,
    normalize_requirements,
)

TEXT = (
    "帮我们招一个JAVA开发工程师,3-5年经验,base北京,薪资15-20K,本科,全职,"
    "要求会Java和Spring Boot,五险一金"
)


def _schema_has_key(node: Any, key: str) -> bool:
    """结构遍历找 JSON Schema 关键字(子串计数会误中 description 文案)。"""
    if isinstance(node, dict):
        return key in node or any(_schema_has_key(v, key) for v in node.values())
    if isinstance(node, list):
        return any(_schema_has_key(v, key) for v in node)
    return False


# ---------------------------------------------------------------------------
# A. 门槛推导纯函数(票载①:后端从归一化串推导,模型不碰)
# ---------------------------------------------------------------------------


class TestDeriveMinDegree:
    @pytest.mark.parametrize(
        ("education", "expected"),
        [
            (None, None),
            ("", None),
            ("不限", None),
            ("学历不限", None),
            ("大专", "大专"),
            ("本科", "本科"),
            ("硕士", "硕士"),
            ("博士", "博士"),
            # 同义词归位(prompt 归一外的双保险)
            ("专科", "大专"),
            ("研究生", "硕士"),
            # 多档并列取最低档为门槛(下限语义)
            ("大专或本科", "大专"),
            ("本科及以上", "本科"),
            # 序枚举之外(初中/高中/域外原文):不强行归桶,宁可无门槛不误杀
            ("初中", None),
            ("高中", None),
            ("985/211优先", None),
            ("会就行", None),
        ],
    )
    def test_boundaries(self, education: Any, expected: Any) -> None:
        assert derive_min_degree(education) == expected, education


class TestDeriveMinYears:
    @pytest.mark.parametrize(
        ("experience", "expected"),
        [
            (None, None),
            ("", None),
            ("不限", None),
            ("经验不限", None),
            # 区间取下界(票载「区间取下界」)
            ("3-5年", 3),
            ("3~5年", 3),
            ("5-8 年", 5),
            # 开放下界
            ("3年以上", 3),
            ("3年+", 3),
            ("5年", 5),
            ("10 年以上经验", 10),
            # 「N年以内/以下」是上限不是门槛——不得倒读成门槛
            ("1年以内", None),
            ("2年以下", None),
            # 上下界同现(review-1 定形):上界句命中即弃,不做判序抢救——宁可无门槛不误杀
            ("3年以上10年以内", None),
            ("5年以上,8年以下", None),
            # 区间先于上界匹配(review-2 定角):连字符区间命中即取下界,不再走上界弃判
            ("3-5年以内", 3),
            # 解析不出数字→None
            ("应届", None),
            ("会就行", None),
        ],
    )
    def test_boundaries(self, experience: Any, expected: Any) -> None:
        assert derive_min_years(experience) == expected, experience


# ---------------------------------------------------------------------------
# B. RequirementDraft:skills 对象形 + $defs 内联(strict 载荷无 $ref)
# ---------------------------------------------------------------------------


class TestDraftSkillsShape:
    def test_ten_key_contract_unchanged(self) -> None:
        # 模型出口面恰好旧 10 键——min_degree/min_years/weights 模型不碰(票载①)
        assert list(RequirementDraft.model_fields) == REQUIREMENT_FIELDS
        assert "min_degree" not in REQUIREMENT_FIELDS
        assert "weights" not in REQUIREMENT_FIELDS

    def test_skills_annotation_object_typed(self) -> None:
        assert RequirementDraft.model_fields["skills"].annotation == Optional[List[SkillRequirement]]
        assert RequirementDraft.model_fields["benefits"].annotation == Optional[List[str]]

    def test_object_form_validates(self) -> None:
        draft = RequirementDraft.model_validate(
            {**{k: None for k in REQUIREMENT_FIELDS}, "skills": [
                {"name": "Java", "required": True},
                {"name": "Go", "required": False},
            ]}
        )
        assert draft.skills is not None
        assert [(s.name, s.required) for s in draft.skills] == [("Java", True), ("Go", False)]

    def test_legacy_string_items_forced_soft(self) -> None:
        """兼容层:#38 旧 prompt 仍吐字符串数组——强制升对象,required=False 兜底
        (不可考数据永不冒充硬条件)。"""
        draft = RequirementDraft.model_validate(
            {**{k: None for k in REQUIREMENT_FIELDS}, "skills": ["Java", "Go"]}
        )
        assert draft.skills is not None
        assert [(s.name, s.required) for s in draft.skills] == [("Java", False), ("Go", False)]

    def test_legacy_comma_string_forced_soft(self) -> None:
        """兼容层再宽一面:整串「Java、Go」也拆,不炸形状重试。"""
        draft = RequirementDraft.model_validate(
            {**{k: None for k in REQUIREMENT_FIELDS}, "skills": "Java、Go,Python"}
        )
        assert draft.skills is not None
        assert [s.name for s in draft.skills] == ["Java", "Go", "Python"]

    def test_strict_payload_inlines_defs(self) -> None:
        """token-plan strict 对 $defs/$ref 支持存疑(票载)→ 载荷必须平铺无引用。

        结构遍历判据(不用子串计数:docstring/description 面本就含 $ref 字样)。
        """
        payload = LLMClient._strict_json_schema(RequirementDraft, "requirement_draft")
        schema = payload["json_schema"]["schema"]
        assert not _schema_has_key(schema, "$ref")
        assert not _schema_has_key(schema, "$defs")
        skills = schema["properties"]["skills"]
        item = next(c for c in skills["anyOf"] if c.get("type") == "array")["items"]
        # 嵌套对象就地内联,两层 additionalProperties 收口
        assert set(item["properties"]) == {"name", "required"}
        assert item["additionalProperties"] is False
        assert set(item["required"]) == {"name", "required"}
        assert schema["additionalProperties"] is False

    def test_schema_method_output_has_no_defs(self) -> None:
        # 覆写面直测:裸 model_json_schema 亦不得漏引用(client 之外还有谁读都安全)
        own = RequirementDraft.model_json_schema()
        assert not _schema_has_key(own, "$defs")
        assert not _schema_has_key(own, "$ref")


# ---------------------------------------------------------------------------
# C. 归一化输出:旧 10 键并存一版 + 扩展键(wire 兼容,票载①)
# ---------------------------------------------------------------------------


class TestNormalizeExtended:
    def draft_fields(self, **overrides: Any) -> Dict[str, Any]:
        base: Dict[str, Any] = {
            "job_title": "JAVA开发工程师",
            "department": None,
            "location": "北京",
            "salary": "15-20K",
            "experience": "3-5年",
            "education": "本科",
            "job_type": "全职",
            "skills": [{"name": "Java", "required": True}, {"name": "Spring", "required": False}],
            "benefits": ["五险一金"],
            "additional_requirements": None,
        }
        base.update(overrides)
        return base

    def test_key_set_old_then_extended(self) -> None:
        out = normalize_requirements(self.draft_fields(), TEXT)
        assert list(out) == NORMALIZED_FIELDS
        # 旧 10 键齐全、相对序不变:skills 仍是名字数组(旧消费方零改动)
        assert [k for k in out if k in REQUIREMENT_FIELDS] == REQUIREMENT_FIELDS
        assert out["skills"] == ["Java", "Spring"]

    def test_skills_detail_hard_soft_preserved(self) -> None:
        out = normalize_requirements(self.draft_fields(), TEXT)
        assert out["skills_detail"] == [
            {"name": "Java", "required": True},
            {"name": "Spring", "required": False},
        ]

    def test_derived_fields_from_normalized_strings(self) -> None:
        out = normalize_requirements(self.draft_fields(), TEXT)
        assert out["min_degree"] == "本科"
        assert out["min_years"] == 3

    def test_derived_follow_null_inputs(self) -> None:
        out = normalize_requirements(self.draft_fields(education="不限", experience="不限"), TEXT)
        assert out["min_degree"] is None and out["min_years"] is None

    def test_legacy_string_skills_soft_and_names(self) -> None:
        out = normalize_requirements(self.draft_fields(skills=["Java", "Spring"]), TEXT)
        assert out["skills"] == ["Java", "Spring"]
        assert all(i["required"] is False for i in out["skills_detail"])

    def test_skills_detail_input_wins_over_legacy_skills(self) -> None:
        """确认回传新形:skills_detail(对象)与 skills(旧字符串)并存时以对象为准。"""
        out = normalize_requirements(
            self.draft_fields(
                skills=["Java", "Kubernetes"],
                skills_detail=[{"name": "Java", "required": True}],
            ),
            TEXT,
        )
        assert out["skills_detail"] == [{"name": "Java", "required": True}]
        assert out["skills"] == ["Java"]

    def test_dedupe_required_wins(self) -> None:
        """同名重复:required=True 优先——显式硬要求不得被同名的软回显稀释。"""
        out = normalize_requirements(
            self.draft_fields(skills=[
                {"name": "Java", "required": False},
                {"name": "Java", "required": True},
            ]),
            TEXT,
        )
        assert out["skills_detail"] == [{"name": "Java", "required": True}]

    def test_none_word_gate_kept(self) -> None:
        # #38 活体闸门在对象形下同样生效
        out = normalize_requirements(self.draft_fields(skills=[{"name": "无其他要求", "required": True}]), TEXT)
        assert out["skills"] == [] and out["skills_detail"] == []


# ---------------------------------------------------------------------------
# D. 权重(票载②:后端默认表,HR 确认表单可改;模型不产)
# ---------------------------------------------------------------------------


class TestWeights:
    def test_default_table(self) -> None:
        out = normalize_requirements({"job_title": "A"}, TEXT)
        assert out["weights"] == DEFAULT_SCORING_WEIGHTS
        assert sum(DEFAULT_SCORING_WEIGHTS.values()) == 100

    def test_confirmed_override(self) -> None:
        out = normalize_requirements({"weights": {"skills": 50, "experience": 30}}, TEXT)
        assert out["weights"] == {"skills": 50, "experience": 30, "education": 20, "additional": 15}

    def test_junk_entries_ignored(self) -> None:
        """未知键/负数/bool/非数值忽略——默认表打底,覆盖只认合法数值。"""
        out = normalize_requirements(
            {"weights": {"bogus": 99, "education": -5, "additional": True, "skills": "高"}},
            TEXT,
        )
        assert out["weights"] == DEFAULT_SCORING_WEIGHTS

    def test_non_dict_weights_falls_back(self) -> None:
        out = normalize_requirements({"weights": "40,25,20,15"}, TEXT)
        assert out["weights"] == DEFAULT_SCORING_WEIGHTS


# ---------------------------------------------------------------------------
# E. 空骨架/兜底/修复指令:同形扩展
# ---------------------------------------------------------------------------


class TestSkeletonsAndRepair:
    def test_empty_requirements_extended(self) -> None:
        out = empty_requirements()
        assert list(out) == NORMALIZED_FIELDS
        assert out["skills_detail"] == [] and out["skills"] == []
        assert out["min_degree"] is None and out["min_years"] is None
        assert out["weights"] == DEFAULT_SCORING_WEIGHTS

    def test_fallback_parse_extended(self) -> None:
        out = fallback_parse(TEXT)
        assert list(out) == NORMALIZED_FIELDS
        assert out["skills"] == ["Java", "Spring"]
        # 兜底不可考硬/软——全软(票载兼容层纪律)
        assert all(i["required"] is False for i in out["skills_detail"])
        assert out["min_degree"] == "本科"
        assert out["min_years"] == 3  # 「3-5年」取下界
        assert out["weights"] == DEFAULT_SCORING_WEIGHTS

    def test_repair_instruction_pins_new_shape(self) -> None:
        text = RequirementParser.REPAIR_INSTRUCTION.format(error_lines="-", keys="、".join(REQUIREMENT_FIELDS))
        assert "required" in text  # 修复指令教对象形,防重试期按旧字符串形再犯
        assert "10 个键" in text


# ---------------------------------------------------------------------------
# F. strict 通道贯通:draft(对象形)→ fields(扩展形)
# ---------------------------------------------------------------------------


class FakeClient:
    def __init__(self, outcomes: List[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls: List[Dict[str, Any]] = []

    async def complete_json(self, messages: List[Dict[str, Any]], **kwargs: Any) -> RequirementDraft:
        self.calls.append({"messages": messages, "kwargs": kwargs})
        outcome = self.outcomes[len(self.calls) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class TestStrictChannelExtended:
    @pytest.mark.asyncio
    async def test_draft_objects_flow_to_extended_fields(self) -> None:
        draft = RequirementDraft.model_validate(
            {
                "job_title": "JAVA开发工程师", "department": None, "location": "北京",
                "salary": "15-20K", "experience": "3-5年", "education": "本科", "job_type": "全职",
                "skills": [{"name": "Java", "required": True}, {"name": "Spring Boot", "required": True}],
                "benefits": ["五险一金"], "additional_requirements": None,
            }
        )
        client = FakeClient([draft])
        result = await RequirementParser(llm_client=client).parse(TEXT, None)
        assert result.degraded is False
        assert list(result.fields) == NORMALIZED_FIELDS
        assert result.fields["skills_detail"] == [
            {"name": "Java", "required": True},
            {"name": "Spring Boot", "required": True},
        ]
        assert result.fields["min_years"] == 3 and result.fields["min_degree"] == "本科"
        assert result.missing == []  # 必填五字段口径不因扩展键改变

    @pytest.mark.asyncio
    async def test_missing_required_contract_unaffected(self) -> None:
        draft = RequirementDraft.model_validate({k: None for k in REQUIREMENT_FIELDS})
        client = FakeClient([draft])
        result = await RequirementParser(llm_client=client).parse(TEXT, None)
        assert result.missing == ["job_title", "location", "salary", "experience", "education"]
