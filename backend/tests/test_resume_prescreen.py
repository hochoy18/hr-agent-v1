"""预筛闸门纯函数钉测(票 #40 验收①:命中/放行/缺字段三类 + veto 可解释)。

全离线:不碰 Dify、不碰库(resolve 锚定链用假 service 桩)。
服务级接线钉测在 `test_resume_prescreen_wiring.py`。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace


from app.prompts.resume import RESUME_EVALUATE_MODEL_USER
from app.services import resume_prescreen as rp
from app.services.job_requirement_service import RequirementRecord


def _fields(**overrides):
    base = {
        "job_title": "后端开发工程师",
        "department": None,
        "location": "上海",
        "salary": "20-35K",
        "experience": "3-5年",
        "education": "本科及以上",
        "job_type": "全职",
        "skills": ["Python", "MySQL"],
        "skills_detail": [
            {"name": "Python", "required": True},
            {"name": "Kubernetes", "required": False},
        ],
        "benefits": ["五险一金"],
        "additional_requirements": "有高并发经验优先",
        "min_degree": "本科",
        "min_years": 3,
        "weights": {"skills": 40, "experience": 25, "education": 20, "additional": 15},
    }
    base.update(overrides)
    return base


def _facts(degree_rank=None, degree_text=None, years_max=None, skill_hits=None):
    return rp.CandidateFacts(
        degree_rank=degree_rank,
        degree_text=degree_text,
        years_max=years_max,
        skill_hits=skill_hits or {},
    )


# ---------------------------------------------------------------- 命中类


class TestVetoes:
    def test_degree_below_floor_vetoes(self):
        outcome = rp.prescreen(_fields(), _facts(degree_rank=0, degree_text="大专"))
        assert outcome.passed is False
        veto = next(v for v in outcome.vetoes if v["field"] == "min_degree")
        assert veto["required"] == "最低「本科」"
        assert veto["found"] == "大专"
        assert "本科" in veto["reason"] and "大专" in veto["reason"]

    def test_years_below_floor_vetoes(self):
        outcome = rp.prescreen(_fields(), _facts(degree_rank=1, degree_text="本科", years_max=2.0))
        assert outcome.passed is False
        veto = next(v for v in outcome.vetoes if v["field"] == "min_years")
        assert veto["required"] == "至少 3 年" and "2 年" in veto["reason"]

    def test_missing_required_skill_vetoes_per_skill(self):
        outcome = rp.prescreen(
            _fields(),
            _facts(
                degree_rank=1,
                degree_text="硕士",
                years_max=5.0,
                skill_hits={"Python": False, "Kubernetes": False},
            ),
        )
        assert outcome.passed is False
        vetoes = [v for v in outcome.vetoes if v["field"] == "skills"]
        # 只否决必选;软性 Kubernetes 缺失不否决
        assert [v["required"] for v in vetoes] == ["必选技能「Python」"]

    def test_multiple_vetoes_all_recorded(self):
        outcome = rp.prescreen(
            _fields(),
            _facts(degree_rank=0, degree_text="大专", years_max=1.0, skill_hits={"Python": False}),
        )
        assert {v["field"] for v in outcome.vetoes} == {"min_degree", "min_years", "skills"}


# ---------------------------------------------------------------- 放行类


class TestPass:
    def test_survivor_passes_all_lines(self):
        outcome = rp.prescreen(
            _fields(),
            _facts(degree_rank=2, degree_text="硕士", years_max=6.0, skill_hits={"Python": True}),
        )
        assert outcome.passed is True
        assert outcome.vetoes == ()
        assert outcome.warnings == ()

    def test_equal_floor_passes(self):
        # 恰好等于最低档:本科 对 min 本科 → 过闸
        assert rp.prescreen(_fields(), _facts(degree_rank=1, degree_text="本科", years_max=3.0,
                                              skill_hits={"Python": True})).passed is True

    def test_untestable_facts_pass_with_warning(self):
        # 硬条件齐但简历抽不出学历/年限:不可考→放行+告警,绝不误杀
        outcome = rp.prescreen(_fields(), _facts())
        assert outcome.passed is True
        assert any("不可考学历" in w for w in outcome.warnings)
        assert any("不可考工作年限" in w for w in outcome.warnings)

    def test_out_of_order_min_degree_passes(self):
        outcome = rp.prescreen(
            _fields(min_degree="高中"),
            _facts(degree_rank=1, degree_text="本科", years_max=4.0, skill_hits={"Python": True}),
        )
        assert outcome.passed is True
        assert any("不在学历序" in w for w in outcome.warnings)


# ---------------------------------------------------------------- 缺字段类


class TestMissingFields:
    def test_empty_fields_pass_with_three_warnings(self):
        # 票载验收第三类:confirmed 无 min_* → 放行并告警
        outcome = rp.prescreen({}, _facts())
        assert outcome.passed is True
        assert outcome.vetoes == ()
        assert sum("学历线" in w for w in outcome.warnings) == 1
        assert sum("年限线" in w for w in outcome.warnings) == 1
        assert sum("技能线" in w for w in outcome.warnings) == 1

    def test_no_required_skill_passes(self):
        # skills_detail 全软:技能线不设门槛
        outcome = rp.prescreen(
            _fields(skills_detail=[{"name": "Vue", "required": False}]),
            _facts(degree_rank=1, degree_text="本科", years_max=4.0),
        )
        assert outcome.passed is True
        assert any("无必选技能" in w for w in outcome.warnings)

    def test_skill_line_passes_when_hits_not_precomputed(self):
        # skill_hits 未预计算(空 dict)→ 放行并告警,不把"没算"当"没中"
        outcome = rp.prescreen(
            _fields(),
            _facts(degree_rank=1, degree_text="本科", years_max=4.0, skill_hits={}),
        )
        assert outcome.passed is True
        assert any("skill_hits" in w or "未预计算" in w for w in outcome.warnings)

    def test_short_name_skill_untestable_passes(self):
        # 短名(<2 字符)核验不成立=不可考 → 放行+告警,不得当"简历未出现"否决(code review 修正)
        outcome = rp.prescreen(
            _fields(skills_detail=[{"name": "C", "required": True}]),
            _facts(degree_rank=1, degree_text="本科", years_max=4.0, skill_hits={"C": None}),
        )
        assert outcome.passed is True
        assert outcome.vetoes == ()
        assert any("不可考" in w for w in outcome.warnings)

    def test_short_name_skill_end_to_end_never_vetoes(self):
        # builder 的 None 与守门员放行拼合:简历字面含 "C" 也不得被误杀
        fields = _fields(skills_detail=[
            {"name": "C", "required": True},
            {"name": "Python", "required": True},
        ])
        hits = rp.match_required_skills("5 年 C 语言经验,精通 Python", fields)
        assert hits["C"] is None and hits["Python"] is True
        outcome = rp.prescreen(
            fields,
            _facts(degree_rank=1, degree_text="本科", years_max=5.0, skill_hits=hits),
        )
        assert outcome.passed is True
        assert any("不可考" in w for w in outcome.warnings)

    def test_malformed_min_years_never_raises(self):
        # 二轮审查修复:需求侧坏值("3-5年"/空串/中文数字/list)不得把 ValueError/
        # TypeError 逸出成整次评估 failed——不可考→放行+告警(与学历线序外同口径)
        facts = _facts(degree_rank=1, degree_text="本科", years_max=1.0, skill_hits={"Python": True})
        for bad in ("3-5年", "", "五年", ["3"], {"y": 3}):
            outcome = rp.prescreen(_fields(min_years=bad), facts)
            assert outcome.passed is True, bad
            assert outcome.vetoes == ()
            assert any("非数字" in w for w in outcome.warnings), bad

    def test_numeric_string_min_years_still_vetoes(self):
        # 字符串数字仍可考:正常走否决,不被上面的防御吞掉
        outcome = rp.prescreen(
            _fields(min_years="5"),
            _facts(degree_rank=1, degree_text="本科", years_max=3.0, skill_hits={"Python": True}),
        )
        assert outcome.passed is False
        assert any(v["field"] == "min_years" for v in outcome.vetoes)


# ---------------------------------------------------------------- 候选事实抽取


class TestExtractCandidateFacts:
    def test_degree_synonyms_and_highest_wins(self):
        facts = rp.extract_candidate_facts("2012.09-2016.06 专科在读;后专升本,获学士学位。")
        assert facts.degree_text == "本科" and facts.degree_rank == 1
        facts2 = rp.extract_candidate_facts("某某大学 硕士研究生(研究生在读)")
        assert facts2.degree_text == "硕士" and facts2.degree_rank == 2

    def test_no_degree_tokens_is_untestable(self):
        facts = rp.extract_candidate_facts("五年 Java 开发经验,主导支付系统重构。")
        assert facts.degree_rank is None and facts.degree_text is None

    def test_four_digit_year_not_counted_as_experience(self):
        facts = rp.extract_candidate_facts("2018年-2021年 任职于某公司,参与项目 3年。")
        assert facts.years_max == 3.0

    def test_short_date_year_not_counted(self):
        # "26年7月"是日期不是年限声明
        facts = rp.extract_candidate_facts("预计26年7月毕业,有 2 年实习经验。")
        assert facts.years_max == 2.0

    def test_decimal_and_range_years(self):
        assert rp.extract_candidate_facts("1.5年项目经验").years_max == 1.5
        assert rp.extract_candidate_facts("工作 3-5年").years_max == 5.0

    def test_chinese_numerals_untestable(self):
        assert rp.extract_candidate_facts("三年工作经验").years_max is None

    def test_match_required_skills_case_insensitive_and_short_name_guard(self):
        fields = _fields(skills_detail=[
            {"name": "python", "required": True},
            {"name": "G", "required": True},
            {"name": "Kubernetes", "required": True},
        ])
        hits = rp.match_required_skills("熟悉 Python 与 Flask 开发", fields)
        assert hits["python"] is True
        assert hits["G"] is None           # 单字母核验不成立=不可考,不是"未出现"
        assert hits["Kubernetes"] is False  # 别名失配按未出现处理(子串判定边界,确认环节写全名)


# ---------------------------------------------------------------- 维度构建与渲染


class TestScoringDimensions:
    def test_four_dimensions_from_weights(self):
        dims = rp.build_scoring_dimensions(_fields())
        assert [d["key"] for d in dims] == ["skills", "experience", "education", "additional"]
        assert [d["max"] for d in dims] == [40, 25, 20, 15]
        assert dims[0]["desc"].startswith("必选：Python")
        assert "加分：Kubernetes" in dims[0]["desc"]
        assert "3-5年" in dims[1]["desc"] and "最低 3 年" in dims[1]["desc"]
        assert "本科及以上" in dims[2]["desc"] and "最低 本科" in dims[2]["desc"]
        assert "有高并发经验优先" in dims[3]["desc"] and "五险一金" in dims[3]["desc"]

    def test_custom_weights_and_empty_fields(self):
        dims = rp.build_scoring_dimensions({"weights": {"skills": 55, "experience": 20, "education": 10, "additional": 15}})
        assert [d["max"] for d in dims] == [55, 20, 10, 15]
        # 空字段仍出四维度(镜像规则"≥4 维度给分值"的形状)
        assert all(d["desc"] and d["max"] for d in dims)

    def test_default_weights_when_missing(self):
        dims = rp.build_scoring_dimensions({})
        assert sum(d["max"] for d in dims) == 100

    def test_rendered_query_shape(self):
        query = rp.render_scoring_dimensions_query(rp.build_scoring_dimensions(_fields()))
        assert "{{scoring_dimensions}}" not in query  # 槽已渲染
        assert '"必选：Python"' in query or "必选：Python" in query
        assert "技能匹配度" in query
        # 输出契约与默认宿主同形:_parse_ai_response 零回退依赖这些锚点
        for anchor in ("返回格式必须是有效的JSON", "- 姓名", "- 毕业院校", '"evaluation_metrics"', '"total_score"'):
            assert anchor in query
            assert anchor in RESUME_EVALUATE_MODEL_USER


# ---------------------------------------------------------------- 匹配链锚定


class _StubReqService:
    def __init__(self, table, fail_convs=()):
        self.table = table
        self.fail_convs = set(fail_convs)
        self.seen = []

    async def resolve_for_downstream(self, conversation_id):
        self.seen.append(conversation_id)
        if conversation_id in self.fail_convs:
            raise RuntimeError("库失联")
        return self.table.get(conversation_id)


def _patch_service(monkeypatch, table, fail_convs=()):
    holder = {}

    def factory(db):
        svc = _StubReqService(table, fail_convs)
        holder["svc"] = svc
        return svc

    monkeypatch.setattr(rp, "JobRequirementService", factory)
    return holder


def _record(conv, version=4):
    return RequirementRecord(
        conversation_id=conv,
        version=version,
        status="confirmed",
        fields=_fields(),
        missing_fields=[],
        channel="strict",
        degraded=False,
        source="agent_chain",
    )


class TestResolveChain:
    def test_primary_anchor_jd_conversation(self, monkeypatch):
        holder = _patch_service(monkeypatch, {"gen-conv": _record("gen-conv")})
        jd = SimpleNamespace(conversation_id="gen-conv")
        rec = asyncio.run(rp.resolve_confirmed_for_jd(object(), jd, "exec-conv"))
        assert rec is not None and rec.version == 4
        assert holder["svc"].seen == ["gen-conv"]  # 主锚命中即止,不再试辅锚

    def test_fallback_to_request_conversation(self, monkeypatch):
        _patch_service(monkeypatch, {"req-conv": _record("req-conv", version=9)})
        jd = SimpleNamespace(conversation_id=None)
        rec = asyncio.run(rp.resolve_confirmed_for_jd(object(), jd, "req-conv"))
        assert rec is not None and rec.version == 9

    def test_no_confirmed_returns_none(self, monkeypatch):
        _patch_service(monkeypatch, {})
        jd = SimpleNamespace(conversation_id="gen-conv")
        assert asyncio.run(rp.resolve_confirmed_for_jd(object(), jd, None)) is None

    def test_db_none_gates_off(self):
        assert asyncio.run(rp.resolve_confirmed_for_jd(None, SimpleNamespace(conversation_id="x"))) is None

    def test_read_failure_degrades_to_no_confirmed(self, monkeypatch):
        holder = _patch_service(monkeypatch, {"good": _record("good")}, fail_convs={"gen-conv"})
        jd = SimpleNamespace(conversation_id="gen-conv")
        rec = asyncio.run(rp.resolve_confirmed_for_jd(object(), jd, None))
        assert rec is None  # 不吞跑到别的锚:读失败=该锚无 confirmed,继续辅锚(此处无)
        assert holder["svc"].seen == ["gen-conv"]


# ---------------------------------------------------------------- wf4 载荷


class TestInterviewPayload:
    def test_payload_contains_required_skills_and_version(self):
        payload = rp.render_interview_requirement_payload(_fields(), 7)
        assert "v7" in payload
        assert "Python" in payload
        assert '"required": true' in payload
        assert "人岗匹配" not in payload  # 票载④边界:不引入匹配话术

    def test_payload_json_body_parses_and_drops_legacy_skills(self):
        payload = rp.render_interview_requirement_payload(_fields(department=None), 3)
        body = payload[payload.index("{"):]
        data = json.loads(body)
        assert "skills" not in data          # 旧名字数组不进载荷(skills_detail 是语义源)
        assert "department" not in data      # 空值不进载荷
        assert data["min_degree"] == "本科"
        assert data["skills_detail"][0] == {"name": "Python", "required": True}

    def test_payload_without_version(self):
        payload = rp.render_interview_requirement_payload(_fields(), None)
        assert "未资产化副本" in payload

    def test_interview_jd_input_switch_and_fallback(self, monkeypatch):
        _patch_service(monkeypatch, {"gen-conv": _record("gen-conv")})
        jd = SimpleNamespace(conversation_id="gen-conv")
        out = asyncio.run(rp.interview_jd_input(object(), jd, None, "原始 JD 文案"))
        assert "结构化 JSON" in out and "原始 JD 文案" not in out
        jd2 = SimpleNamespace(conversation_id=None)
        assert asyncio.run(rp.interview_jd_input(object(), jd2, None, "原始 JD 文案")) == "原始 JD 文案"
