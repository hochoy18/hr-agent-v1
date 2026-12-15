"""字段级规则断言引擎:对 _parse_requirements 的产物跑 expected/missing/absent_text。

评分口径与 dify 套件同构:每个 op 是一个 metric(1.0/0.0),
用例 rules_ok = 全部 metric 满;不做数值补偿(对齐「零回退」验收线)。

run_format_rules 是 Issue #14 改写票后补的「原始输出格式纪律」线:链侧
_safe_json_loads 会剥 ``` 围栏、从散文里抠 {.*}、裸 json.loads 失败才空,
_normalize_requirements 又会补键/丢键/把字符串 skills 拆成数组——清洗后的
parsed 对这些违规完全不可见(兜底不命中、裁判拿的是 json.dumps(parsed)),
所以必须拿清洗前的原始响应单独测,否则 prompt 新增的格式指令等于没测。
"""
from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

from jd_parse_cases import JdParseCase, REQUIREMENT_FIELDS

FORMAT_METRIC_KEYS = (
    "format.no_fences",
    "format.bare_object",
    "format.json_loads",
    "format.exact_keys",
    "format.list_fields",
    "format.scalar_types",
)


def run_rules(parsed: Dict[str, Any], case: JdParseCase) -> Tuple[Dict[str, float], List[str]]:
    """返回 (metric_scores, failures)。failures 是人读明细,进报告与断言消息。

    #38:必填判据直接用 requirement_parser.missing_required_fields(唯一实现,
    链侧/评测侧同一口径,不再绕 service 薄委托)。
    """
    from app.services.requirement_parser import missing_required_fields
    scores: Dict[str, float] = {}
    failures: List[str] = []

    for fname, spec in case.expected.items():
        value = parsed.get(fname)
        for op, want in spec.items():
            ok = _check(op, value, want)
            key = f"{fname}.{op}"
            scores[key] = 1.0 if ok else 0.0
            if not ok:
                failures.append(f"{key}: 期望 {want!r},实际 {value!r}")

    if case.missing is not None:
        actual = list(missing_required_fields(parsed))
        if "exact" in case.missing:
            want = sorted(case.missing["exact"])
            ok = sorted(actual) == want
            scores["missing.exact"] = 1.0 if ok else 0.0
            if not ok:
                failures.append(f"missing.exact: 期望 {want},实际 {sorted(actual)}")
        if "contains" in case.missing:
            want = case.missing["contains"]
            missing_set = set(actual)
            absent = [f for f in want if f not in missing_set]
            ok = not absent
            scores["missing.contains"] = 1.0 if ok else 0.0
            if not ok:
                failures.append(f"missing.contains: 未标出 {absent},实际缺失 {sorted(missing_set)}")

    if case.absent_text:
        blob = json.dumps(
            {k: v for k, v in parsed.items() if v is not None},
            ensure_ascii=False,
        )
        leaked = [t for t in case.absent_text if t in blob]
        scores["absent_text"] = 1.0 if not leaked else 0.0
        if leaked:
            failures.append(f"absent_text 泄漏原句/注入文本: {leaked}")

    return scores, failures


def _check(op: str, value: Any, want: Any) -> bool:
    if op == "is_null":
        return value is None
    if op == "equals":
        return value == want
    if op == "contains":
        return isinstance(value, str) and want in value
    if op == "contains_all":
        return isinstance(value, str) and all(w in value for w in want)
    if op == "not_contains":
        return isinstance(value, str) and want not in value
    if op == "regex":
        return isinstance(value, str) and re.search(str(want), value) is not None
    if op == "in":
        return value in want
    if op == "not_in":
        # null 空真通过:「不在错误桶里」对未提取同样成立;要求非空请另配 is_null/equals
        return value not in want
    if op == "list_type":
        return isinstance(value, list)
    if op == "list_equals":
        return isinstance(value, list) and sorted(map(str, value)) == sorted(map(str, want))
    if op == "list_contains":
        return isinstance(value, list) and all(w in value for w in want)
    if op == "list_min_len":
        return isinstance(value, list) and len(value) >= int(want)
    raise AssertionError(f"未知 op(加载器应已拦截): {op}")


def _skill_item_ok(item: Any) -> bool:
    """#39 改写票:prompt 钉死 skills 为对象数组——恰 {name, required} 两键,
    name 非空字符串、required 布尔;字符串项/缺键/夹带权重键均算违规(旧形状归兼容层,
    不属新指令的合格输出)。"""
    return (
        isinstance(item, dict)
        and set(item) == {"name", "required"}
        and isinstance(item.get("name"), str)
        and bool(item["name"].strip())
        and isinstance(item.get("required"), bool)
    )


def run_format_rules(raw: Optional[str]) -> Tuple[Dict[str, float], List[str]]:
    """对清洗前的原始 LLM 响应跑格式纪律断言(零 token、零网络)。

    指标与改写票新增指令一一对应:
    - format.no_fences    ← "不要 markdown 代码块围栏"
    - format.bare_object  ← "JSON 前后不得有任何其他文字"
    - format.json_loads   ← "只输出一个 JSON 对象"(裸 loads,不抠不移)
    - format.exact_keys   ← "必须恰好包含以下 10 个键"(不多不少不重复)
    - format.list_fields  ← #39 改写后:"skills 为 {name,required} 对象数组、benefits 为字符串数组"
    - format.scalar_types ← 值域只允许 字符串/数组/null(不冒数字/嵌套对象)

    解析失败时 exact_keys/list_fields/scalar_types 三项记 0(六项指标恒在,
    rule_score 分母不漂移),明细标注「前置 JSON 解析失败」,避免误读成三个独立违规。
    """
    scores: Dict[str, float] = {}
    failures: List[str] = []

    def _add(key: str, ok: bool, want: str, actual: Any) -> None:
        scores[key] = 1.0 if ok else 0.0
        if not ok:
            failures.append(f"{key}: 期望 {want},实际 {actual!r}")

    text = (raw or "").strip()
    _add("format.no_fences", "```" not in (raw or ""), "无 ``` 围栏", (raw or "")[:80])
    _add(
        "format.bare_object",
        bool(text) and text.startswith("{") and text.endswith("}"),
        "首 { 尾 } 裸 JSON 对象",
        text[:80],
    )

    obj: Any = None
    dup: List[str] = []
    try:
        def _pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
            dup.extend(k for k, n in Counter(k for k, _ in pairs).items() if n > 1)
            return dict(pairs)

        obj = json.loads(text, object_pairs_hook=_pairs)
        ok = isinstance(obj, dict)
        _add("format.json_loads", ok, "裸 json.loads 可解析的对象", None if ok else type(obj).__name__)
    except Exception as exc:
        _add("format.json_loads", False, "裸 json.loads 可解析的对象", f"{type(exc).__name__}: {exc}")

    if not isinstance(obj, dict):
        for key in FORMAT_METRIC_KEYS[3:]:
            scores[key] = 0.0
            failures.append(f"{key}: 期望 —,前置 JSON 解析失败,未评")
        return scores, failures

    keys = sorted(obj)
    _add(
        "format.exact_keys",
        not dup and set(obj) == set(REQUIREMENT_FIELDS),
        "恰好 10 键且不重复",
        f"重复键={dup}" if dup else f"多出/缺失={sorted(set(keys) ^ set(REQUIREMENT_FIELDS))}",
    )
    bad_list = []
    if "skills" in obj:
        v = obj["skills"]
        if not (isinstance(v, list) and all(_skill_item_ok(e) for e in v)):
            bad_list.append("skills")
    if "benefits" in obj:
        v = obj["benefits"]
        if not (isinstance(v, list) and all(isinstance(e, str) for e in v)):
            bad_list.append("benefits")
    _add("format.list_fields", not bad_list, "skills 对象数组(name/required)、benefits 字符串数组", bad_list or "ok")
    bad_val = [
        f for f, v in obj.items()
        if not (v is None or isinstance(v, (str, list)))
    ]
    _add("format.scalar_types", not bad_val, "值域 str/list/null", bad_val or "ok")
    return scores, failures
