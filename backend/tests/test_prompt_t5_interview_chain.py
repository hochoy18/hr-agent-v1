"""T5 面试链接线测试(Issue #6):interview 分组三宿主 + judge 裁判 system。

与 T3/T4 同纪律(spec 测试决策):
- **调用点只断言解析行为与名字绑定**,期望字节由 catalog 事实源 + 数据块组装
  (不复制文案字面);白名单关闭态与迁移前逐字节一致的总判据在
  scripts/prompt_render_diff.py 的 `interview.*`/`judge.*` 键;真实 registry
  开启态复核见 scripts/test_langfuse_p2_prompts.py(回滚机制钉在本文件,操作面
  见 docs/runbook-langfuse.md §四 三板斧;MLflow 时代 p5 演练脚本已随 Issue #21
  净退场删除,历史见 git);
- fake registry 替换 ``loader._fetch_from_registry``,全程不连真实 server;
- **AC2 钉住**:rules JSON 渲染的档位文本按数据块素材处理——模板字面里只有
  ``{{rule_header}}/{{field_definitions}}/{{scoring_rules}}`` 槽、无烘焙档位文本,
  registry 版宿主文案再变,渲染注入的仍是当前规则文件的口径;
- **AC4 钉住**:结果元数据 prompt_version 来自 registry 解析(name@vN / name@fallback),
  自研常量 `v3.5-rule-scored` 退役。
"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.prompts import loader
from app.prompts.catalog import (
    INTERVIEW_ANALYSIS,
    INTERVIEW_QA_JUDGE,
    INTERVIEW_SPEAKER_ROLE,
    JUDGE_DIFY_EVAL,
    JUDGE_DIFY_EVAL_SYSTEM,
    PROMPTS,
)
from app.prompts.interview import (
    ANALYSIS_SYSTEM,
    ANALYSIS_USER,
    QA_JUDGE_SYSTEM,
    QA_JUDGE_USER,
    SPEAKER_ROLE_SYSTEM,
    SPEAKER_ROLE_USER,
)
from app.prompts.loader import (
    SOURCE_FALLBACK,
    _RegistryPrompt,
    clear_prompt_cache,
    load_prompt,
)
from app.rules.render import render_derivation_rubric, render_qa_rubric, render_rule_header
from app.services import interview_service as iv
from app.services.qa_pairing import QAPair

# ---- 样本数据(与 scripts/prompt_render_diff.py interview 节同输入) ----

CAND = "张三"
POS = "后端工程师"
ROSTER = "- 张三（12 段,3400 字）\n- 面试官A（15 段,5100 字）"
SAMPLE = "张三(00:00:05): 好的\n面试官A(00:00:10): 介绍下你的项目"

PAIRS = [
    QAPair(index=0, question="请做个自我介绍。", answer="我在上一家公司负责订单系统,处理量日均十万单。",
           question_turns=[0], answer_turns=[1], question_speakers=["面试官A"], answer_speaker="张三"),
    QAPair(index=1, question="并发量多少?", answer="", question_turns=[2], answer_turns=[],
           question_speakers=["面试官A"], answer_speaker=""),
    QAPair(index=2, question="为什么换工作?", answer="想转向更偏架构的岗位。", question_turns=[3, 4],
           answer_turns=[5], question_speakers=["面试官A", "面试官B"], answer_speaker="张三"),
]

QA_PAIRS = [
    {"question": "请做个自我介绍。", "answer": "我在上一家公司负责订单系统。", "verdict": "切题",
     "substance": "data", "followup": "deep", "note": "给出了模块与量级。"},
    {"question": "并发量多少?", "answer": "", "verdict": "未作答", "substance": "",
     "followup": "none", "note": "候选人没有回应。"},
    {"question": "为什么换工作?", "answer": "想转向更偏架构的岗位。", "verdict": "部分切题",
     "substance": "claim", "followup": "surface", "note": "只给动机没给依据。"},
    {"question": "订单系统怎么拆的?", "answer": "按业务域拆了四个服务。", "verdict": "切题",
     "substance": "data", "followup": "none", "note": "给出了拆分口径。"},
]

UNPROMPTED = [SimpleNamespace(speaker="张三", text="我先介绍一下自己。\n五年后端经验。")]

INTERVIEW_STUB = SimpleNamespace(
    candidate_name=CAND, candidate_position=POS,
    transcript="面试官A(00:00:01): 请自我介绍\n张三(00:00:05): 我负责订单系统\n"
               "面试官A(00:00:20): 并发多少\n张三(00:00:30): 日均十万单",
)
DIALOGUE = SimpleNamespace(
    text="面试官A(00:00:01): 请自我介绍\n张三(00:00:05): 我负责订单系统",
    candidate_speaker="张三",
)


def fill(template: str, **kw) -> str:
    for k, v in kw.items():
        template = template.replace("{{%s}}" % k, str(v))
    return template


def load_judge_module():
    """dify_eval_judge 依赖 tests/dify_deepeval/conftest 的路径注入,顶层测试自备。"""
    import sys
    from pathlib import Path

    here = Path(__file__).resolve().parent / "dify_deepeval"
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    import dify_eval_judge

    return dify_eval_judge


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """钉死配置与缓存:不继承本机 .env,interview/judge 白名单默认关闭,零串扰。"""
    monkeypatch.delenv(loader.PROMPT_PIN_ENV, raising=False)  # T6:裸 env 漏进 shell 不翻转本套件
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_GROUPS", "", raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_LABEL", "production", raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_CACHE_TTL_SECONDS", 60, raising=False)
    clear_prompt_cache()
    yield
    clear_prompt_cache()


def enable(monkeypatch, groups: str):
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_GROUPS", groups, raising=False)


def install_fakes(monkeypatch, by_name: dict):
    """按名字返回 registry 载荷(或异常实例则抛出);返回 calls 记录。"""
    calls: list = []

    def _fetch(name, alias):
        calls.append((name, alias))
        if name not in by_name:  # 未布 fake 的名字按"registry 失联"处理→回退兜底
            raise KeyError(f"fake registry 无此名字: {name}")
        result = by_name[name]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(loader, "_fetch_from_registry", _fetch)
    return calls


# ---- 事实源模板:槽位形状 + 档位文本未烘焙(AC2 的模板侧) ----


class TestTemplateShapes:
    def test_rule_slots_are_placeholders_not_baked_rubric(self):
        """档位文本按数据块素材处理:模板里只有槽,没有渲染成品字面。"""
        assert "{{rule_header}}" in QA_JUDGE_SYSTEM
        assert "{{field_definitions}}" in QA_JUDGE_SYSTEM
        assert "判定口径版本" not in QA_JUDGE_SYSTEM  # render_rule_header 成品
        assert "{{scoring_rules}}" in ANALYSIS_SYSTEM
        assert "总分权重" not in ANALYSIS_SYSTEM
        assert render_qa_rubric() not in QA_JUDGE_SYSTEM
        assert render_derivation_rubric() not in ANALYSIS_SYSTEM

    def test_slot_sets_exact(self):
        from app.prompts.loader import _declared_slots

        assert _declared_slots(PROMPTS[INTERVIEW_SPEAKER_ROLE].template) == {
            "candidate_name", "position", "roster", "sample",
        }
        assert _declared_slots(PROMPTS[INTERVIEW_QA_JUDGE].template) == {
            "rule_header", "field_definitions", "candidate_name", "pair_count", "groups",
        }
        assert _declared_slots(PROMPTS[INTERVIEW_ANALYSIS].template) == {
            "scoring_rules", "candidate", "position", "speaker_section",
            "qa_section", "stats_section", "unprompted_section", "dimensions",
        }
        assert _declared_slots(PROMPTS[JUDGE_DIFY_EVAL].template) == set()

    def test_names_and_groups_registered(self):
        for name in (INTERVIEW_SPEAKER_ROLE, INTERVIEW_QA_JUDGE, INTERVIEW_ANALYSIS):
            assert name.startswith("interview.")
            resolved = load_prompt(name)
            assert resolved.source == SOURCE_FALLBACK  # hermetic 关闭态直通
        assert JUDGE_DIFY_EVAL == "judge.dify_eval"
        # 每宿主一个往返形状:system + user 两条(ADR 0003)
        for name in (INTERVIEW_SPEAKER_ROLE, INTERVIEW_QA_JUDGE, INTERVIEW_ANALYSIS):
            assert [m["role"] for m in PROMPTS[name].template] == ["system", "user"]

    def test_self_authored_version_constant_retired(self):
        """AC4:自研 prompt 版本号常量退役,全仓不再存在。"""
        assert not hasattr(iv, "INTERVIEW_ANALYSIS_PROMPT_VERSION")
        import app.prompts as prompts_pkg
        assert not hasattr(prompts_pkg, "INTERVIEW_ANALYSIS_PROMPT_VERSION")

    def test_judge_prompt_addressable_by_name(self):
        """AC3:judge prompt 按名字可被评估套件引用(catalog 常量 + 兜底形状)。"""
        assert PROMPTS[JUDGE_DIFY_EVAL].template == [
            {"role": "system", "content": JUDGE_DIFY_EVAL_SYSTEM}
        ]


# ---- 调用点:白名单关闭态 = 迁移前逐字节(接缝输出对照事实源组装) ----


class TestCallSiteOffWhitelist:
    def test_speaker_role_roundtrip_bytes_and_zero_network(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        system, user = iv.speaker_role_messages(CAND, POS, ROSTER, SAMPLE)
        assert system == SPEAKER_ROLE_SYSTEM
        assert user == fill(
            SPEAKER_ROLE_USER, candidate_name=CAND, position=POS, roster=ROSTER, sample=SAMPLE
        )
        assert user.endswith("\n\n请输出 JSON。")
        assert calls == []

    def test_qa_judge_roundtrip_rules_from_current_rule_file(self, monkeypatch):
        """判定组数据块 + 头部骨架组装;档位文本注入的是当前 rules 渲染成品。"""
        calls = install_fakes(monkeypatch, {})
        system, user = iv.qa_judge_messages(PAIRS, CAND)
        assert user == fill(
            QA_JUDGE_USER,
            candidate_name=CAND,
            pair_count=len(PAIRS),
            groups="\n\n".join([
                "[0] 轮0-1\nQ: 请做个自我介绍。\nA: 我在上一家公司负责订单系统,处理量日均十万单。",
                "[1] 轮2\nQ: 并发量多少?\nA: （候选人没有回应）",
                "[2] 轮3-5\nQ: 为什么换工作?\nA: 想转向更偏架构的岗位。",
            ]),
        )
        assert render_rule_header() in system
        assert render_qa_rubric() in system
        assert user.startswith(f"【候选人】{CAND}\n【待判定的问答组】共 {len(PAIRS)} 组")
        assert "[1] 轮2\nQ: 并发量多少?\nA: （候选人没有回应）" in user  # 组号/轮号/空答兜底
        assert "[0] 轮0-1" in user and "[2] 轮3-5" in user
        assert calls == []

    def test_qa_judge_empty_pairs_short_circuits(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        assert iv.qa_judge_messages([], CAND) == ("", "")
        assert calls == []  # 空组不回退到渲染

    def test_analysis_normal_variant_sections(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        system, user, version = iv.analysis_messages(INTERVIEW_STUB, None, DIALOGUE, QA_PAIRS, UNPROMPTED)
        assert render_derivation_rubric() in system
        assert user.startswith("请评估以下候选人本次面试的表现。")
        assert f"【候选人】{CAND}\n【应聘岗位】{POS}\n" in user
        assert "【问答配对结果（Q/A 均为转写原文；已全量抽取，打分依据此结果，不要在输出里重复它）】" in user
        assert "【判定统计（由程序按上述组的标签算出，问答一致性与事实信息量以这里的落档为准）】" in user
        assert "【开场自述（候选人先开口、没有对应提问的轮次，原文）】" in user
        assert user.endswith(f"dimensions 只能是：{'、'.join(iv.RESPONSE_DIMENSIONS)}。")
        assert version == f"{INTERVIEW_ANALYSIS}@fallback"  # AC4 关闭态
        assert calls == []

    def test_analysis_fallback_variant_unchanged(self, monkeypatch):
        """配对失败兜底:同一名字同一模板,转写节选走 speaker_section 槽。"""
        calls = install_fakes(monkeypatch, {})
        dialogue = SimpleNamespace(
            text="面试官A(00:00:01): 请自我介绍\n张三(00:00:05): 我负责订单系统",
            candidate_speaker=None,
        )
        _, user, _ = iv.analysis_messages(INTERVIEW_STUB, None, dialogue, None, None)
        assert "【候选人说话人标签】未匹配到" in user
        assert "【面试转写内容（问答配对抽取失败，未提供配对结果；请按系统要求先在内部自行配对，再打分）】" in user
        assert "【问答配对结果" not in user
        assert calls == []

    def test_analysis_candidate_falls_back_to_resume(self, monkeypatch):
        install_fakes(monkeypatch, {})
        interview = SimpleNamespace(candidate_name=None, candidate_position=None, transcript="")
        resume = SimpleNamespace(candidate_name="李四", candidate_position="算法工程师")
        _, user, _ = iv.analysis_messages(interview, resume, DIALOGUE, QA_PAIRS, None)
        assert "【候选人】李四\n【应聘岗位】算法工程师" in user


# ---- 调用点:registry 命中绑名字;宿主版本演进不影响档位口径(AC2) ----


class TestCallSiteRegistryHit:
    def test_qa_judge_registry_wording_with_current_rules_material(self, monkeypatch):
        """registry 版宿主文案变了(v7),档位口径仍来自当前规则文件——随宿主走、不单立。"""
        marked = QA_JUDGE_SYSTEM.replace("你是面试问答的判定员", "【v7】你是面试问答的判定员")
        calls = install_fakes(monkeypatch, {
            INTERVIEW_QA_JUDGE: _RegistryPrompt(version=7, prompt=[
                {"role": "system", "content": marked},
                {"role": "user", "content": QA_JUDGE_USER},
            ]),
        })
        enable(monkeypatch, "interview")
        system, user = iv.qa_judge_messages(PAIRS, CAND)
        assert system.startswith("【v7】")
        assert render_qa_rubric() in system  # 当前规则文件口径,不随 registry 版冻结
        assert calls == [(INTERVIEW_QA_JUDGE, "production")]

    def test_analysis_version_tag_from_registry(self, monkeypatch):
        marked = ANALYSIS_SYSTEM.replace("你是资深面试评估专家", "【v9】你是资深面试评估专家")
        calls = install_fakes(monkeypatch, {
            INTERVIEW_ANALYSIS: _RegistryPrompt(version=9, prompt=[
                {"role": "system", "content": marked},
                {"role": "user", "content": ANALYSIS_USER},
            ]),
        })
        enable(monkeypatch, "interview")
        system, _, version = iv.analysis_messages(INTERVIEW_STUB, None, DIALOGUE, QA_PAIRS, None)
        assert system.startswith("【v9】")
        assert version == f"{INTERVIEW_ANALYSIS}@v9"  # AC4:版本字段来自 registry
        assert calls == [(INTERVIEW_ANALYSIS, "production")]

    def test_judge_resolves_by_name(self, monkeypatch):
        dej = load_judge_module()
        calls = install_fakes(monkeypatch, {
            JUDGE_DIFY_EVAL: _RegistryPrompt(version=2, prompt=[
                {"role": "system", "content": "【judge v2】你是严格的评估裁判，只输出 JSON，不输出解释。"},
            ]),
        })
        enable(monkeypatch, "judge")
        msgs = dej.QwenJudgeModel._messages("GEval 模板正文")
        assert msgs[0]["content"].startswith("【judge v2】")
        assert msgs[1]["content"] == "GEval 模板正文"
        assert calls == [(JUDGE_DIFY_EVAL, "production")]

    def test_judge_off_whitelist_zero_network(self, monkeypatch):
        """评估套件离线纪律:白名单不含 judge 时,_messages 直取兜底字面,零解析。"""
        dej = load_judge_module()
        calls = install_fakes(monkeypatch, {})
        msgs = dej.QwenJudgeModel._messages("x")
        assert msgs[0]["content"] == JUDGE_DIFY_EVAL_SYSTEM
        assert calls == []


# ---- 形状守卫:registry 改坏不炸业务 ----


class TestShapeGuards:
    def test_removed_groups_slot_falls_back_with_warning(self, monkeypatch, caplog):
        """UI 直改删掉 {{groups}} → 判定组数据会静默丢 → 双向相等守卫回退兜底。"""
        bad_user = QA_JUDGE_USER.replace("{{groups}}", "(此处应有问答组)")
        install_fakes(monkeypatch, {
            INTERVIEW_QA_JUDGE: _RegistryPrompt(version=8, prompt=[
                PROMPTS[INTERVIEW_QA_JUDGE].template[0],
                {"role": "user", "content": bad_user},
            ]),
        })
        enable(monkeypatch, "interview")
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            system, user = iv.qa_judge_messages(PAIRS, CAND)
        assert "[0] 轮0-1" in user  # 兜底形状,数据没丢
        assert render_qa_rubric() in system
        assert any(INTERVIEW_QA_JUDGE in r.getMessage() for r in caplog.records)

    def test_baked_rubric_in_registry_falls_back_to_slot_shape(self, monkeypatch, caplog):
        """registry 版把档位烘焙死(删了 {{scoring_rules}} 槽)→ 口径会随宿主冻结 → 守卫回退。"""
        bad = PROMPTS[INTERVIEW_ANALYSIS].template[0]["content"].replace(
            "{{scoring_rules}}", "总分权重：问答一致性 35% + 事实信息量 35% + 逻辑条理性 15% + 表达组织能力 15%"
        )
        install_fakes(monkeypatch, {
            INTERVIEW_ANALYSIS: _RegistryPrompt(version=4, prompt=[
                {"role": "system", "content": bad},
                PROMPTS[INTERVIEW_ANALYSIS].template[1],
            ]),
        })
        enable(monkeypatch, "interview")
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            system, _, version = iv.analysis_messages(INTERVIEW_STUB, None, DIALOGUE, QA_PAIRS, None)
        assert render_derivation_rubric() in system  # 兜底形状,口径仍是当前规则文件
        assert version == f"{INTERVIEW_ANALYSIS}@fallback"
        assert any(INTERVIEW_ANALYSIS in r.getMessage() for r in caplog.records)


# ---- 分组隔离 ----


class TestGroupRollbackIsolation:
    def test_interview_and_judge_groups_independent(self, monkeypatch):
        """judge 开、interview 关:interview 三宿主零网络回兜底,judge 走 registry。"""
        marked = "【judge 开】" + JUDGE_DIFY_EVAL_SYSTEM
        calls = install_fakes(monkeypatch, {
            JUDGE_DIFY_EVAL: _RegistryPrompt(version=1, prompt=[{"role": "system", "content": marked}]),
            INTERVIEW_QA_JUDGE: _RegistryPrompt(version=1, prompt=PROMPTS[INTERVIEW_QA_JUDGE].template),
        })
        enable(monkeypatch, "judge")
        dej = load_judge_module()

        assert dej.QwenJudgeModel._messages("q")[0]["content"] == marked
        system, user = iv.qa_judge_messages(PAIRS, CAND)
        assert user.startswith(f"【候选人】{CAND}")
        assert calls == [(JUDGE_DIFY_EVAL, "production")]  # interview 零解析

    def test_interview_enabled_alone_does_not_touch_rag(self, monkeypatch):
        """反向隔离:interview 进白名单不牵连已灰度的 rag 分组。"""
        calls = install_fakes(monkeypatch, {
            INTERVIEW_SPEAKER_ROLE: _RegistryPrompt(
                version=3,
                prompt=[
                    {"role": "system", "content": "【不应被解析】" + SPEAKER_ROLE_SYSTEM},
                    PROMPTS[INTERVIEW_SPEAKER_ROLE].template[1],
                ],
            ),
        })
        enable(monkeypatch, "interview")
        system, _ = iv.speaker_role_messages(CAND, POS, ROSTER, SAMPLE)
        assert system.startswith("【不应被解析】")  # interview 开启态解析
        from app.prompts.catalog import RAG_ANSWER

        rag = load_prompt(RAG_ANSWER)  # rag 不在本组白名单:零网络直通兜底
        assert rag.source == SOURCE_FALLBACK and rag.version is None
        assert calls == [(INTERVIEW_SPEAKER_ROLE, "production")]


# ---- 链路级:后台评估链输出结构与迁移前一致(AC1)+ prompt_version 落结果 ----


def _model_reply(dim_scores=("问答一致性", "事实信息量", "逻辑条理性", "表达组织能力")) -> str:
    dims = [
        {"name": name, "evidence": "我负责订单系统", "reason": "给出了数据", "score": 3, "max": 4, "status": "scored"}
        for name in dim_scores
    ]
    return json.dumps({
        "dimensions": dims, "risk_signals": [], "summary": "总体尚可",
        "strengths": ["数据具体"], "risks": [], "recommendation": "待定", "confidence": "中",
    }, ensure_ascii=False)


def _assert_chain_structure(result: dict, llm_sink: list, analysis_system_prefix: str) -> None:
    """AC1 评估链输出结构断言:开启态与关闭态同一把尺子(=迁移前结构)。

    维度序固定、元数据键齐、rule_version 与 prompt_version 独立、两次往返
    (先逐组判定后打分)、判定 system 是问答判定宿主;analysis_system_prefix
    参数化是为让 registry 版宿主文案(v11 标记)也能过同一结构判据。
    """
    assert set(result) >= {
        "total_score", "score_basis", "dimensions", "qa_pairs", "risk_signals",
        "execution", "summary", "strengths", "risks", "recommendation",
        "confidence", "insufficient", "notes", "prompt_version", "rule_version",
    }
    assert [d["name"] for d in result["dimensions"]] == list(iv.RESPONSE_DIMENSIONS)
    assert result["rule_version"]  # 规则文件版本字段不受本次迁移影响
    assert len(llm_sink) == 2  # 两次往返:先逐组判定、后打分
    assert llm_sink[0]["system"].startswith("你是面试问答的判定员")
    assert llm_sink[1]["system"].startswith(analysis_system_prefix)


class TestChainIntegration:
    @pytest.fixture()
    def llm_sink(self, monkeypatch):
        """替换 LLMService.generate_structured:按 system 归属派发判定/打分回复,捕获往返。"""
        calls: list = []

        class FakeLLMService:
            async def generate_structured(self, system_prompt, user_prompt, **kwargs):
                calls.append({"system": system_prompt, "user": user_prompt, "kwargs": kwargs})
                if system_prompt.startswith("你是面试问答的判定员"):
                    judgements = [
                        {"index": i, "verdict": "切题", "substance": "data", "followup": "none", "note": "有数据"}
                        for i in range(2)
                    ]
                    return json.dumps({"judgements": judgements}, ensure_ascii=False)
                return _model_reply()

        monkeypatch.setattr(iv, "LLMService", FakeLLMService)
        return calls

    @pytest.mark.asyncio
    async def test_full_chain_structure_and_metadata_off_whitelist(self, llm_sink, monkeypatch):
        """AC1:白名单关闭态,评估链输出结构断言与迁移前一致;AC4:版本字段标兜底。"""
        result = await iv._run_analysis(INTERVIEW_STUB, None)
        _assert_chain_structure(result, llm_sink, "你是资深面试评估专家")
        assert result["prompt_version"] == f"{INTERVIEW_ANALYSIS}@fallback"

    @pytest.mark.asyncio
    async def test_full_chain_structure_and_metadata_on_registry(self, llm_sink, monkeypatch):
        """AC1+AC4:interview 加入白名单后,同一把结构尺子照过,版本字段来自 registry。"""
        install_fakes(monkeypatch, {
            INTERVIEW_ANALYSIS: _RegistryPrompt(
                version=11,
                prompt=[
                    {"role": "system", "content": "【线上 v11】你是资深面试评估专家。剩下的骨架保持不变。{{scoring_rules}}"},
                    PROMPTS[INTERVIEW_ANALYSIS].template[1],
                ],
            ),
        })
        enable(monkeypatch, "interview")
        result = await iv._run_analysis(INTERVIEW_STUB, None)
        _assert_chain_structure(result, llm_sink, "【线上 v11】")
        assert result["prompt_version"] == f"{INTERVIEW_ANALYSIS}@v11"
        assert render_derivation_rubric() in llm_sink[1]["system"]  # 档位素材仍由规则文件供给

    @pytest.mark.asyncio
    async def test_registry_outage_never_breaks_evaluation(self, llm_sink, monkeypatch, caplog):
        """AC1 底线:server 失联,链路照常出结果(兜底常量),绝不打断评估。"""
        install_fakes(monkeypatch, {
            INTERVIEW_QA_JUDGE: ConnectionError("server down"),
            INTERVIEW_ANALYSIS: ConnectionError("server down"),
        })
        enable(monkeypatch, "interview")
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            result = await iv._run_analysis(INTERVIEW_STUB, None)
        _assert_chain_structure(result, llm_sink, "你是资深面试评估专家")
        assert result["prompt_version"] == f"{INTERVIEW_ANALYSIS}@fallback"
