"""jd_parse_cases.json 的加载与静态校验(零网络)。

schema(Issue #14 封板共识):
- 用例级:id/name/message/memory?/expected/missing?/absent_text?/rubric/tags/source
- expected:字段名(须在 10 键契约内)→ op 字典;同字段多 op 为 AND
- op:equals/contains/contains_all/not_contains/regex/in/not_in/is_null/
      list_type/list_equals/list_contains/list_min_len
- 契约字段集合与 app/prompts 的 10 键一致;新增键会被链侧白名单丢弃,故禁止。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

BACKEND_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CASES_PATH = BACKEND_ROOT / "evals" / "jd_parse_cases" / "jd_parse_cases.json"

REQUIREMENT_FIELDS = frozenset(
    {
        "job_title",
        "department",
        "location",
        "salary",
        "experience",
        "education",
        "job_type",
        "skills",
        "benefits",
        "additional_requirements",
    }
)

_ALLOWED_OPS = frozenset(
    {
        "equals",
        "contains",
        "contains_all",
        "not_contains",
        "regex",
        "in",
        "not_in",
        "is_null",
        "list_type",
        "list_equals",
        "list_contains",
        "list_min_len",
    }
)

# 需要值本身为 dict/list 的 op 不做类型强校验,交给运行期;但 is_null 值必须为 true
_CASE_ID_RE = re.compile(r"^jp_[a-z0-9_]+$")


class CaseSpecError(ValueError):
    """用例集自身不合法——是评测资产缺陷,必须红,不能当成 prompt 质量结论。"""


@dataclass
class JdParseCase:
    id: str
    name: str
    message: str
    source: str
    rubric: str
    tags: List[str] = field(default_factory=list)
    memory: str = ""
    expected: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    missing: Optional[Dict[str, Any]] = None
    absent_text: List[str] = field(default_factory=list)


def load_cases(path: Optional[Path] = None) -> List[JdParseCase]:
    data = json.loads((path or DEFAULT_CASES_PATH).read_text(encoding="utf-8"))
    cases: List[JdParseCase] = []
    seen: set[str] = set()
    for raw in data.get("cases", []):
        case = _parse_case(raw)
        if case.id in seen:
            raise CaseSpecError(f"用例 id 重复: {case.id}")
        seen.add(case.id)
        cases.append(case)
    if not cases:
        raise CaseSpecError("用例集为空")
    return cases


def _parse_case(raw: Dict[str, Any]) -> JdParseCase:
    cid = str(raw.get("id", ""))
    if not _CASE_ID_RE.match(cid):
        raise CaseSpecError(f"用例 id 需形如 jp_xxx: {cid!r}")
    for key in ("name", "message", "rubric"):
        if not str(raw.get(key, "")).strip():
            raise CaseSpecError(f"用例 {cid} 缺 {key}")
    expected = raw.get("expected") or {}
    if not isinstance(expected, dict) or not expected:
        raise CaseSpecError(f"用例 {cid} 的 expected 必须是非空对象")
    for fname, spec in expected.items():
        if fname not in REQUIREMENT_FIELDS:
            raise CaseSpecError(f"用例 {cid} 断言了契约外字段 {fname}(10 键白名单会丢弃它)")
        if not isinstance(spec, dict) or not spec:
            raise CaseSpecError(f"用例 {cid}.{fname} 的 op 字典为空")
        for op in spec:
            if op not in _ALLOWED_OPS:
                raise CaseSpecError(f"用例 {cid}.{fname} 含未知 op: {op}")
            if op == "regex":
                try:
                    re.compile(str(spec[op]))  # 坏正则静态炸
                except re.error as exc:
                    raise CaseSpecError(f"用例 {cid}.{fname} 正则非法: {exc}") from exc
        if spec.get("is_null") is not None and spec["is_null"] is not True:
            raise CaseSpecError(f"用例 {cid}.{fname} is_null 只支持 true")
    missing = raw.get("missing")
    if missing is not None:
        if not isinstance(missing, dict) or set(missing) - {"exact", "contains"}:
            raise CaseSpecError(f"用例 {cid} 的 missing 只支持 exact/contains 键")
        for key in ("exact", "contains"):
            if key in missing and not isinstance(missing[key], list):
                raise CaseSpecError(f"用例 {cid} 的 missing.{key} 必须是数组")
    absent = raw.get("absent_text") or []
    if not isinstance(absent, list) or any(not isinstance(t, str) for t in absent):
        raise CaseSpecError(f"用例 {cid} 的 absent_text 必须是字符串数组")
    return JdParseCase(
        id=cid,
        name=raw["name"],
        message=raw["message"],
        source=str(raw.get("source", "new")),
        rubric=raw["rubric"],
        tags=[str(t) for t in raw.get("tags", [])],
        memory=str(raw.get("memory", "")),
        expected=expected,
        missing=missing,
        absent_text=[str(t) for t in absent],
    )
