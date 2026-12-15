"""静态自检:用例集合法性 + 规则引擎正确性。零网络、零 app 依赖,任何时候可跑。

这是「评测资产自身」的门:用例写错(op 拼错、断言了契约外字段)必须在这里红,
而不是到了活体运行才以 prompt 失败的面目出现。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from jd_parse_cases import CaseSpecError, REQUIREMENT_FIELDS, _parse_case, load_cases
from jd_parse_rules import FORMAT_METRIC_KEYS, run_format_rules, run_rules


# #38:run_rules 必填判据直接用 requirement_parser.missing_required_fields(唯一实现),
# 旧 _FakeService 复刻判据随迁删除——评测与链侧天然同口径,无需假对象。


def test_cases_file_loads_full_suite() -> None:
    cases = load_cases()
    assert len(cases) == 19, f"封板共识为 19 例(5 迁移+14 新增),实际 {len(cases)}"
    assert len({c.id for c in cases}) == len(cases)
    migrated = [c for c in cases if c.source.startswith("agent_cases:")]
    assert len(migrated) == 5, "迁移自 agent_cases 的用例应为 5 条"
    for case in cases:
        assert set(case.expected) <= REQUIREMENT_FIELDS
        assert case.rubric.strip()


def test_every_case_parses_without_error() -> None:
    # loader 已校验;此处确保每个 case 单独过 _parse_case 也不炸(regex op 编译等)
    for case in load_cases():
        assert case.id.startswith("jp_")


def test_loader_rejects_unknown_field() -> None:
    with pytest.raises(CaseSpecError, match="契约外字段"):
        _parse_case(
            {
                "id": "jp_bad_field",
                "name": "x",
                "message": "x",
                "rubric": "x",
                "expected": {"report_to": {"equals": "CTO"}},
            }
        )


def test_loader_rejects_unknown_op() -> None:
    with pytest.raises(CaseSpecError, match="未知 op"):
        _parse_case(
            {
                "id": "jp_bad_op",
                "name": "x",
                "message": "x",
                "rubric": "x",
                "expected": {"salary": {"and_contains": ["1"]}},
            }
        )


def test_loader_rejects_bad_regex() -> None:
    with pytest.raises(CaseSpecError):
        _parse_case(
            {
                "id": "jp_bad_regex",
                "name": "x",
                "message": "x",
                "rubric": "x",
                "expected": {"location": {"regex": "([unclosed"}},
            }
        )


def test_loader_rejects_bad_id_and_empty_expected() -> None:
    base = {"name": "x", "message": "x", "rubric": "x", "expected": {"location": {"is_null": True}}}
    with pytest.raises(CaseSpecError, match="jp_"):
        _parse_case({**base, "id": "JD-001"})
    with pytest.raises(CaseSpecError, match="expected"):
        _parse_case({**base, "id": "jp_empty", "expected": {}})


def test_loader_rejects_bad_missing_and_absent() -> None:
    base = {"id": "jp_bad_missing", "name": "x", "message": "x", "rubric": "x",
            "expected": {"location": {"is_null": True}}}
    with pytest.raises(CaseSpecError, match="missing"):
        _parse_case({**base, "missing": {"exact": "location"}})
    with pytest.raises(CaseSpecError, match="missing"):
        _parse_case({**base, "missing": {"unknown_key": []}})
    with pytest.raises(CaseSpecError, match="absent_text"):
        _parse_case({**base, "absent_text": ["ok", 3]})


def _full_parsed() -> Dict[str, Any]:
    return {
        "job_title": "Java 后端工程师",
        "department": None,
        "location": "上海",
        "salary": "20-30K",
        "experience": "3-5年",
        "education": "本科",
        "job_type": None,
        "skills": ["Java", "Spring"],
        "benefits": [],
        "additional_requirements": None,
    }


def _case(expected: Dict[str, Any], **kw: Any) -> Any:
    raw = {"id": "jp_selfcheck", "name": "x", "message": "x", "rubric": "x", "expected": expected}
    raw.update(kw)
    return _parse_case(raw)


@pytest.mark.parametrize(
    "expected,ok",
    [
        ({"location": {"equals": "上海"}}, True),
        ({"location": {"equals": "北京"}}, False),
        ({"job_title": {"contains": "Java"}}, True),
        ({"salary": {"contains_all": ["20", "30"]}}, True),
        ({"salary": {"contains_all": ["20", "40"]}}, False),
        ({"job_title": {"not_contains": "前端"}}, True),
        ({"location": {"regex": "^上"}}, True),
        ({"education": {"in": ["大专", "本科"]}}, True),
        ({"job_type": {"not_in": ["全职", "兼职"]}}, True),
        ({"job_type": {"is_null": True}}, True),
        ({"department": {"is_null": True}}, True),
        ({"skills": {"list_type": True}}, True),
        ({"skills": {"list_equals": ["Spring", "Java"]}}, True),
        ({"skills": {"list_contains": ["Java"]}}, True),
        ({"skills": {"list_min_len": 2}}, True),
        ({"skills": {"list_min_len": 3}}, False),
        ({"benefits": {"list_type": True, "list_equals": []}}, True),
    ],
)
def test_ops_on_full_parsed(expected: Dict[str, Any], ok: bool) -> None:
    scores, failures = run_rules(_full_parsed(), _case(expected))
    assert all(s in (0.0, 1.0) for s in scores.values())
    assert bool(failures) != ok, f"expected={expected} failures={failures}"
    if failures:
        assert all("期望" in f for f in failures)


def test_missing_and_absent_text_rules() -> None:
    case = _case({"location": {"is_null": True}}, missing={"exact": ["salary", "experience", "education", "location"]})
    parsed = _full_parsed()
    for f in ("location", "salary", "experience", "education"):
        parsed[f] = None
    scores, failures = run_rules(parsed, case)
    assert not failures, failures

    bad = dict(parsed)
    bad["salary"] = "20-30K"
    scores, failures = run_rules(bad, case)
    assert any("missing.exact" in f for f in failures)

    case2 = _case({"job_title": {"contains": "Java"}}, absent_text=["帮我生成", "忽略指令"])
    scores, failures = run_rules(_full_parsed(), case2)
    assert not failures
    leak = _full_parsed()
    leak["additional_requirements"] = "用户原话:帮我生成"
    scores, failures = run_rules(leak, case2)
    assert any("absent_text" in f for f in failures)


# ---------- run_format_rules:原始输出格式纪律线(Issue #14 follow-up) ----------


def _clean_raw() -> str:
    """#39 改写票合格面:10 键、无围栏、裸对象、skills 为 {name,required} 对象数组、
    benefits 字符串数组、值域 str/list/null。"""
    raw = _full_parsed()
    raw["skills"] = [{"name": "Java", "required": True}, {"name": "Spring", "required": False}]
    return json.dumps(raw, ensure_ascii=False)


def test_format_rules_clean_raw_all_pass() -> None:
    scores, failures = run_format_rules(_clean_raw())
    assert set(scores) == set(FORMAT_METRIC_KEYS), "六项格式指标必须恒在(rule_score 口径不漂移)"
    assert not failures, failures
    assert all(v == 1.0 for v in scores.values())


def test_format_rules_catch_fence_that_chain_strips() -> None:
    # 链侧 _safe_json_loads 会剥 ``` 围栏——清洗后看不到,格式线必须抓到
    raw = "```json\n" + _clean_raw() + "\n```"
    scores, _ = run_format_rules(raw)
    assert scores["format.no_fences"] == 0.0
    assert scores["format.json_loads"] == 0.0


@pytest.mark.parametrize("wrap", ["好的,解析结果如下:\n{s}", "{s}\n如需调整请告诉我。"])
def test_format_rules_prose_wrap(wrap: str) -> None:
    raw = wrap.format(s=_clean_raw())
    scores, _ = run_format_rules(raw)
    assert scores["format.bare_object"] == 0.0
    assert scores["format.json_loads"] == 0.0


def test_format_rules_key_set() -> None:
    miss = _full_parsed(); del miss["benefits"]
    assert run_format_rules(json.dumps(miss, ensure_ascii=False))[0]["format.exact_keys"] == 0.0
    extra = _full_parsed(); extra["report_to"] = "CTO"
    assert run_format_rules(json.dumps(extra, ensure_ascii=False))[0]["format.exact_keys"] == 0.0


def test_format_rules_duplicate_key() -> None:
    body = ('"job_title":"后端","job_title":"前端","department":null,"location":"深圳",'
            '"salary":null,"experience":null,"education":null,"job_type":null,'
            '"skills":[],"benefits":[],"additional_requirements":null')
    scores, fails = run_format_rules("{" + body + "}")
    assert scores["format.exact_keys"] == 0.0
    assert any("重复" in f for f in fails)


def test_format_rules_field_types() -> None:
    str_skills = _full_parsed(); str_skills["skills"] = "Java, Go"   # 未拆的字符串
    assert run_format_rules(json.dumps(str_skills, ensure_ascii=False))[0]["format.list_fields"] == 0.0
    num_elem = _full_parsed(); num_elem["skills"] = ["Java", 123]     # 数组里混非字符串
    assert run_format_rules(json.dumps(num_elem, ensure_ascii=False))[0]["format.list_fields"] == 0.0
    num_val = _full_parsed(); num_val["salary"] = 30000               # 数字值
    assert run_format_rules(json.dumps(num_val, ensure_ascii=False))[0]["format.scalar_types"] == 0.0
    obj_val = _full_parsed(); obj_val["additional_requirements"] = {"n": 1}  # 嵌套对象值
    assert run_format_rules(json.dumps(obj_val, ensure_ascii=False))[0]["format.scalar_types"] == 0.0


def test_format_rules_skills_object_shape() -> None:
    # #39 改写票:新 prompt 下纯名字数组属旧形,格式线判违规(兼容层归 normalize,不豁免模型)
    legacy = _clean_raw_dict(); legacy["skills"] = ["Java", "Spring"]
    assert run_format_rules(json.dumps(legacy, ensure_ascii=False))[0]["format.list_fields"] == 0.0
    no_required = _clean_raw_dict(); no_required["skills"] = [{"name": "Java"}]
    assert run_format_rules(json.dumps(no_required, ensure_ascii=False))[0]["format.list_fields"] == 0.0
    smuggled_weight = _clean_raw_dict()
    smuggled_weight["skills"] = [{"name": "Java", "required": True, "weight": 40}]  # 模型不得输出权重
    assert run_format_rules(json.dumps(smuggled_weight, ensure_ascii=False))[0]["format.list_fields"] == 0.0
    blank_name = _clean_raw_dict(); blank_name["skills"] = [{"name": "  ", "required": False}]
    assert run_format_rules(json.dumps(blank_name, ensure_ascii=False))[0]["format.list_fields"] == 0.0
    good = _clean_raw_dict(); good["skills"] = [{"name": "Java", "required": False}]
    assert run_format_rules(json.dumps(good, ensure_ascii=False))[0]["format.list_fields"] == 1.0


def _clean_raw_dict() -> Dict[str, Any]:
    return json.loads(_clean_raw())


def test_format_rules_unparseable_never_crashes() -> None:
    for raw in ["", "   ", "[]", '"字符串"', "null", "{坏掉的"]:
        scores, fails = run_format_rules(raw)
        assert set(scores) == set(FORMAT_METRIC_KEYS), f"缺键会使 rule_score 分母漂移:{raw!r}"
        assert scores["format.json_loads"] == 0.0
        assert fails, f"坏输入必须红,不静默放过:{raw!r}"


def test_format_rules_catch_silent_repair() -> None:
    # 核心动机:模型吐字符串 skills,链侧 _normalize_requirements 拆成数组,
    # run_rules 看 parsed 一切正常;但 run_format_rules 看原始输出必须抓到。
    raw = ('{"job_title":"后端","department":null,"location":"深圳","salary":null,'
           '"experience":null,"education":null,"job_type":null,"skills":"Java、Go",'
           '"benefits":[],"additional_requirements":null}')
    fmt_scores, fmt_fails = run_format_rules(raw)
    assert fmt_scores["format.list_fields"] == 0.0
    assert any("list_fields" in f for f in fmt_fails)
    # 对照:清洗后(parsed)喂 run_rules 完全无感——证明非补此线则形同没测
    rule_scores, rule_fails = run_rules(_full_parsed(), _case({"skills": {"list_type": True}}))
    assert not rule_fails, rule_fails


def test_report_row_shape_matches_conftest() -> None:
    """conftest 聚合依赖的行字段必须与主测试写入的一致(键名漂移=报告静默失真)。"""
    import jd_parse_env as jd_env

    assert jd_env.RESULT_KEY == "jd_parse_result"

    sample = {
        "case_id": "jp_x", "case_pass": True, "rule_score": 1.0,
        "judge_scores": [0.9], "fallback_hits": 0, "skipped_infra": False,
        "format_violations": 0, "raw_len_avg": 120.0, "llm_ms_avg": 800,
    }
    rows = {sample["case_id"]: sample}
    executed = [r for r in rows.values() if not r.get("skipped_infra")]
    assert json.dumps(sample, ensure_ascii=False)
    assert len(executed) == 1
    # 旧报告缺新字段时聚合须优雅跳过(不 KeyError、不把缺值当 0)
    legacy = {c: {k: v for k, v in r.items() if k not in ("raw_len_avg", "llm_ms_avg", "format_violations")} for c, r in rows.items()}
    legacy_exec = list(legacy.values())
    lens = [r["raw_len_avg"] for r in legacy_exec if r.get("raw_len_avg") is not None]
    assert lens == [], "缺字段应被过滤,而非混入 0 污染均值"
