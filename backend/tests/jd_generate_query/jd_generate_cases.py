"""JD 生成评测用例的加载与静态校验(零网络、零 LLM)。

与 `tests/jd_parse_deepeval/jd_parse_cases.py` 同纪律:
- 资产问题(字段缺、id 撞、op 不认识)= `CaseSpecError`,在**用例执行前**炸,
  绝不混进"质量结论"(skip/fail 的语义留给活体基础设施与指标);
- 模板事实源分离:旧版基线 = 本文件常量 `BASELINE_JD_GENERATE_QUERY_USER`
  (逐字节等于 registry `jd.generate_query@1`,2026-12-07 核对);新版 = 代码常量
  `app.prompts.dify_queries.JD_GENERATE_QUERY_USER`,registry 模式为同步后显式重验。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

_HERE = Path(__file__).resolve().parent
_CASES_DIR = _HERE.parents[1] / "evals" / "agent_cases" / "jd_generate_query"

CASES_DIR = _CASES_DIR

# 生产 build_jd_query 的标签字段(resources.py 岗位画像卡口径);
# 工作类型/福利待遇不在标签里——只活在 message 自由文本,规则据此设计。
LABEL_KEYS: Tuple[str, ...] = (
    "岗位名称", "部门", "工作地点", "薪资范围", "经验要求", "学历要求", "技能要求",
)

# expected/missing 引用的解析字段名(与 agent_cases 数据 schema 对齐)
FIELD_NAMES = frozenset(
    {"job_title", "location", "salary", "experience", "education", "job_type",
     "benefits", "skills", "department", "company"}
)

_ALLOWED_OPS = frozenset(
    {"contains", "equals", "regex", "is_null", "list_type", "list_equals", "contains_all"}
)

_CASE_ID_RE = re.compile(r"^jp_jd_[a-z0-9_]+$")

# 旧版一行骨架(= registry @1 = dify_queries.py 注释里被替换掉的原文)
BASELINE_JD_GENERATE_QUERY_USER = (
    "请基于以下招聘需求生成一份专业、完整、适合发布的中文岗位JD："
    "{{requirements}}{{label_lines}}"
)


class CaseSpecError(Exception):
    """评测资产自身坏了——这是数据缺陷,不是模型质量问题。"""


@dataclass
class JdGenerateCase:
    id: str
    name: str
    category: str
    source: str
    rubric: str
    tags: List[str]
    message: str
    fields: Dict[str, str]
    expected: Dict[str, Dict[str, object]]
    missing: List[str]
    forbidden_output: List[str]
    must_contain: List[str] = field(default_factory=list)

    @property
    def input_text(self) -> str:
        """渲染进 {{requirements}} 的需求文本(与生产 _generate_jd 传参同形)。"""
        return self.message

    @property
    def benefits_missing(self) -> bool:
        return "benefits" in self.missing


def load_cases(cases_dir: Optional[Path] = None) -> List[JdGenerateCase]:
    """加载 4 个分类 JSON,排序返回;任何 schema 问题立刻 CaseSpecError。"""
    directory = Path(cases_dir) if cases_dir else _CASES_DIR
    paths = sorted(directory.glob("*.json"))
    if not paths:
        raise CaseSpecError(f"用例目录为空: {directory}")

    cases: List[JdGenerateCase] = []
    seen: Dict[str, Path] = {}
    for path in paths:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            raise CaseSpecError(f"{path.name}: 读取失败 {exc}") from exc
        category = str(doc.get("name") or "").strip()
        if not category:
            raise CaseSpecError(f"{path.name}: 缺顶层 name(分类名)")
        rows = doc.get("case")
        if not isinstance(rows, list) or not rows:
            raise CaseSpecError(f"{path.name}: case 数组缺失或为空")
        for raw in rows:
            spec = _parse_case(path, category, raw)
            if spec.id in seen:
                raise CaseSpecError(
                    f"{spec.id}: id 重复({seen[spec.id].name} 与 {path.name})"
                )
            seen[spec.id] = path
            cases.append(spec)
    if len(cases) < 10:
        raise CaseSpecError(f"用例过少({len(cases)}),不足以支撑四线门禁")
    return cases


def _parse_case(path: Path, category: str, raw: Mapping[str, object]) -> JdGenerateCase:
    def bad(msg: str) -> "CaseSpecError":
        return CaseSpecError(f"{path.name}/{raw.get('id', '?')}: {msg}")

    if not isinstance(raw, dict):
        raise bad("case 条目不是对象")
    cid = str(raw.get("id") or "")
    if not _CASE_ID_RE.match(cid):
        raise bad(f"id 不合命名规范 {_CASE_ID_RE.pattern}: {cid!r}")
    for key in ("name", "message", "rubric"):
        if not str(raw.get(key) or "").strip():
            raise bad(f"缺 {key}")

    fields = raw.get("fields")
    if not isinstance(fields, dict):
        raise bad("缺 fields(标签字段 dict,可为空但不可缺)")
    for label, value in fields.items():
        if label not in LABEL_KEYS:
            raise bad(f"fields 键 {label!r} 不在生产标签集 {LABEL_KEYS}")
        if not isinstance(value, str) or not value.strip():
            raise bad(f"fields[{label!r}] 必须是非空字符串")

    expected = raw.get("expected")
    if not isinstance(expected, dict) or not expected:
        raise bad("缺 expected(逐字段断言)")
    for fname, spec in expected.items():
        if fname not in FIELD_NAMES:
            raise bad(f"expected 引用未知字段 {fname!r}")
        if not isinstance(spec, dict):
            raise bad(f"expected[{fname!r}] 不是 op dict")
        unknown = set(spec) - _ALLOWED_OPS
        if unknown:
            raise bad(f"expected[{fname!r}] 含未知 op {sorted(unknown)}")

    missing_raw = raw.get("missing")
    if isinstance(missing_raw, dict):
        missing = missing_raw.get("exact")
    else:
        missing = missing_raw
    if not isinstance(missing, list) or any(m not in FIELD_NAMES for m in missing):
        raise bad(f"missing.exact 非法: {missing_raw!r}")

    for key in ("forbidden_output", "must_contain"):
        value = raw.get(key, [])
        if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
            raise bad(f"{key} 必须是字符串数组")
    tags = raw.get("tags", [])
    if not isinstance(tags, list):
        raise bad("tags 必须是数组")

    return JdGenerateCase(
        id=cid,
        name=str(raw["name"]),
        category=category,
        source=str(raw.get("source") or ""),
        rubric=str(raw["rubric"]),
        tags=[str(t) for t in tags],
        message=str(raw["message"]),
        fields={str(k): str(v) for k, v in fields.items()},
        expected={str(k): dict(v) for k, v in expected.items()},
        missing=[str(m) for m in missing],
        forbidden_output=[str(x) for x in raw.get("forbidden_output", [])],
        must_contain=[str(x) for x in raw.get("must_contain", [])],
    )


def resolve_new_template() -> Tuple[str, Dict[str, str]]:
    """新版模板与溯源。默认代码常量(事实源);registry 模式为显式重验通道。

    为什么默认不读 registry:`.env` 白名单含 jd 组且 `jd.generate_query` 现值 @1
    仍是旧一行骨架——直接从 registry 取"新版"会把旧文案当新版跑完四线,得出
    完全反向的结论。@2 经 `scripts/sync_prompts.py` 注册后,用
    `JD_GENERATE_NEW_FROM_REGISTRY=1`(或 `PROMPT=jd.generate_query@2`)切到实发字节。
    """
    import jd_generate_env as env

    if not env.new_from_registry():
        from app.prompts.dify_queries import JD_GENERATE_QUERY_USER

        return JD_GENERATE_QUERY_USER, {"new_source": "code_constant",
                                        "pin": "app.prompts.dify_queries"}
    from app.prompts.catalog import JD_GENERATE_QUERY
    from app.prompts.loader import load_prompt

    resolved = load_prompt(JD_GENERATE_QUERY, cache_ttl_seconds=0)
    template = resolved.template
    if isinstance(template, list):  # chat 形状:取 user 段
        template = next(
            (m.get("content", "") for m in template if m.get("role") == "user"), "")
    if not isinstance(template, str) or not template.strip():
        raise CaseSpecError("registry 模板解析为空(检查 loader 回退是否被静默吞掉)")
    version = f"@{resolved.version}" if resolved.version is not None else "(无版本)"
    return template, {
        "new_source": f"registry:{resolved.source}",
        "pin": f"{resolved.name}{version}{'' if not resolved.pinned else ' (PROMPT注入)'}",
    }


def render_query(template: str, requirements: str, fields: Mapping[str, str]) -> str:
    """按生产同规则渲染:标签行走 _label_lines/_label_block(dify_queries 复用)。"""
    from app.prompts.dify_queries import _label_block, _label_lines

    return template.replace("{{requirements}}", requirements).replace(
        "{{label_lines}}", _label_block(_label_lines(dict(fields))))
