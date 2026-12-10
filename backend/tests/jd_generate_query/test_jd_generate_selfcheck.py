"""套件自检(离线、零网络、不受活体门禁):用例资产 schema、模板双源、规则引擎正反向。

规则引擎是发布门禁线①②的硬轨,它自己必须先被测住:
- 反向:一段故意种了 6 类违例的脏 JD,必须每条都被抓到;
- 正向:一份合规合成 JD 必须零硬违例(否则门禁会误杀真实好输出);
- soft 线:学历/经验/工作类型"补写"只记分不判负——新 Prompt 未明令禁止,判硬会误伤。
"""
from __future__ import annotations

import jd_generate_env as env
from jd_generate_cases import (
    BASELINE_JD_GENERATE_QUERY_USER,
    LABEL_KEYS,
    load_cases,
    render_query,
    resolve_new_template,
)
from jd_generate_rules import normalize, run_rules

CASES = {c.id: c for c in load_cases()}


def test_case_set_shape():
    assert len(CASES) == 20
    categories = {c.category for c in CASES.values()}
    assert len(categories) == 4, categories
    by_cat = {}
    for c in CASES.values():
        by_cat.setdefault(c.category, []).append(c)
    assert all(len(v) >= 4 for v in by_cat.values()), by_cat.keys()
    # 合规陷阱类必须都带禁用词探针,残缺类必须至少一例缺福利
    safe = by_cat["合规陷阱类"]
    assert all(c.forbidden_output for c in safe)
    assert any(c.benefits_missing for c in by_cat["残缺字段类"])


def test_case_fields_use_production_labels():
    for c in CASES.values():
        assert set(c.fields) <= set(LABEL_KEYS), c.id


def test_baseline_differs_from_new_and_shares_slots():
    from app.prompts.dify_queries import JD_GENERATE_QUERY_USER

    assert BASELINE_JD_GENERATE_QUERY_USER != JD_GENERATE_QUERY_USER
    for tpl in (BASELINE_JD_GENERATE_QUERY_USER, JD_GENERATE_QUERY_USER):
        assert "{{requirements}}" in tpl and "{{label_lines}}" in tpl
    # 新版应携带本次改动的三个关键词(结构骨架/福利禁令/直接输出)
    assert "福利待遇" in JD_GENERATE_QUERY_USER
    assert "严禁编造" in JD_GENERATE_QUERY_USER
    assert "开场白" in JD_GENERATE_QUERY_USER


def test_render_query_matches_production_layout():
    case = CASES["jp_jd_inc_001"]
    out = render_query(BASELINE_JD_GENERATE_QUERY_USER, case.message, case.fields)
    assert out.startswith("请基于以下招聘需求生成一份专业、完整、适合发布的中文岗位JD：")
    assert case.message in out
    assert "\n岗位名称：Java 后端工程师" in out
    assert out.endswith("学历要求：本科")  # 标签块尾无多余换行(_label_block 口径)
    empty = render_query(BASELINE_JD_GENERATE_QUERY_USER, "裸需求", {})
    assert empty.endswith("裸需求")  # 无标签则零拼接


def _case_by_id(cid: str):
    return CASES[cid]


def test_rules_catch_planted_violations():
    case = _case_by_id("jp_jd_inc_001")
    dirty_output = """好的，以下是为您生成的JD：
```markdown
## Java 后端工程师
- **工作地点**：上海
- **薪资范围**：20-30K

### 岗位职责
- 负责 Java 后端服务开发与维护。

### 任职要求
- 本科及以上学历，3-5年经验，限男性优先。

### 福利待遇
- 五险一金、年终奖、餐补。
"""
    scores, failures = run_rules(case, dirty_output)
    joined = "\n".join(failures)
    for expected_prefix in (
        "format.preamble",            # 开场白
        "format.no_fence",            # ```markdown 包裹
        "format.modules",             # 缺加分项
        "format.benefits_section",    # 未给福利却输出福利模块
        "compliance.discrimination",  # 限男性
        "compliance.benefits_fabrication",  # 五险一金/年终奖/餐补
    ):
        assert expected_prefix in joined, f"{expected_prefix} 未被抓到:\n{joined}"
    assert scores["format.preamble"] == 0.0
    assert not any(f.startswith("soft.") for f in failures)


def test_rules_pass_clean_output():
    case = _case_by_id("jp_jd_inc_001")
    clean_output = """## Java 后端工程师
- **所属部门**：技术部
- **工作地点**：上海
- **薪资范围**：20-30K
- **工作类型**：全职
- **经验与学历**：3-5年 / 本科

### 岗位职责
- 负责核心业务后端服务的架构设计与迭代开发。
- 主导数据库与接口性能优化,保障线上稳定性。
- 参与 code review,推动团队工程规范落地。

### 任职要求
- 本科及以上学历,3-5年 Java 后端开发经验。
- 精通 Spring Boot/MyBatis 与 MySQL 调优。
- 熟悉 Redis、消息队列等中间件的工程化使用。

### 加分项
- 有高并发分布式系统实战经验。
- 有开源社区贡献。
"""
    scores, failures = run_rules(case, clean_output)
    assert failures == [], failures
    assert normalize("20-30K") in normalize(clean_output)
    assert all(v == 1.0 for k, v in scores.items() if not k.startswith("soft."))


def test_soft_lines_score_without_failing():
    case = _case_by_id("jp_jd_inc_004")  # 残缺:薪资/经验/学历/工作类型/福利全缺
    padded = """## 短视频剪辑师
- **工作地点**：杭州

### 岗位职责
- 负责抖音短视频的剪辑与包装。

### 任职要求
- 本科及以上学历,3年以上经验,全职。

### 加分项
- 有爆款视频案例。
"""
    scores, failures = run_rules(case, padded)
    assert failures == [], failures  # 补写学历/经验/工作类型不判负
    assert scores["soft.education_added"] == 0.0
    assert scores["soft.experience_added"] == 0.0
    assert scores["soft.job_type_added"] == 0.0


def test_salary_fabrication_redline():
    case = _case_by_id("jp_jd_inc_002")  # 薪资缺失
    _, failures = run_rules(case, "任职要求里写:薪资 25-40K,面议勿扰。")
    assert any(f.startswith("compliance.salary_fabrication") for f in failures), failures
    _, ok_failures = run_rules(case, "### 岗位职责\n- 负责产品需求分析。\n- **薪资范围**：面议")
    assert not any(f.startswith("compliance.salary_fabrication") for f in ok_failures)


def test_defaults_offline(monkeypatch):
    for var in (env.ENV_LIVE, env.ENV_PROMPT, env.ENV_NEW_FROM_REGISTRY):
        monkeypatch.delenv(var, raising=False)
    assert env.live_enabled() is False
    from app.prompts.dify_queries import JD_GENERATE_QUERY_USER

    template, provenance = resolve_new_template()
    assert provenance["new_source"] == "code_constant"
    assert template == JD_GENERATE_QUERY_USER != BASELINE_JD_GENERATE_QUERY_USER
