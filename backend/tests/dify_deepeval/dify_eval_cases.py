"""Dify 评估用例的数据结构、加载与输出解析。

数据源是 `evals/dify_cases/dify_cases.json`（人工维护的用例基线），但套件**不直接读它**：
先由 `scripts/gen_dify_deepeval_cases.py` 生成一份 deepeval 形态的用例集
`evals/dify_cases/dify_deepeval_cases.json`（LLMTestCase 形状 + markers + skip + judge 配置），
pytest 只消费生成物。好处：

- 字段映射（`query→input`、规则数据→`metadata`、`tags→markers`、`pending→skip`）在生成时一次定死，
  可 review、可 diff，用例文件即套件的真实执行契约；
- 生成物可以按需增删改（补字段、拆 case、调阈值），反过来不影响 Dify 侧的基线数据；
- source 与生成物一致性由 sha256 保证（`test_dify_case_set.py` 做漂移检查）。

用例模型本身从旧脚本化评估（git 7dd1a13^:backend/app/evaluations/dify_eval_models.py）移植。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

# 票 #40 起纳入 type=3(简历评估):闸门幸存者的结构化维度 query 形状进镜像。
SUPPORTED_WORKFLOW_TYPES = {1, 2, 3}

CASE_SET_SCHEMA_VERSION = 1

# 裁判默认阈值，对齐旧 dify_llm_judge 的 score >= 0.75
DEFAULT_JUDGE_THRESHOLD = 0.75
_JUDGE_PARAMS_DEFAULT = ["INPUT", "ACTUAL_OUTPUT"]

# 归一化后允许注册为 pytest marker 的标签（其余标签只进 metadata，避免 CJK/未知标记污染 `-m`）。
# 与 pyproject [tool.pytest.ini_options].markers 一一对应。
_MARKER_WHITELIST = {
    "tier_l1",
    "tier_l2",
    "tier_l3",
    "tier_l4",
    "needs_judge_conflict",
    "needs_judge_compliance",
    "needs_judge_rewrite",
    "needs_judge_no_bonus",
    "needs_judge_weight_sum",
    "pending_evaluator_ext",
    "flaky_section_alias",
}

# 依赖尚未实现的权重求和指标：v1 直接 skip。
_PENDING_EVALUATOR_EXT_MARKER = "pending_evaluator_ext"
PENDING_SKIP_REASON = (
    "权重求和检查依赖尚未实现的 ScoringWeightSumMetric（evaluator_ext）；"
    "Dify 侧已知间歇缺陷（维度合计 105/115）。见 evals/Dify工作流评估.md 的 Phase 2 条目。"
)


def _normalize_tag(tag: str) -> str:
    """`tier:L1` / `needs_judge:conflict` / `source:new` → 小写、`:`/`-`/空格 → `_`。"""
    return re.sub(r"[\s:\-]+", "_", str(tag).strip()).lower()


@dataclass
class DifyEvalCase:
    """单条 Dify 工作流固定评估样例。

    从 source（dify_cases.json）或生成物（dify_deepeval_cases.json）任一路径构造，
    两者的公共字段一致，生成路径额外带 markers/skip/judge 三块声明。
    """

    id: str
    name: str
    workflow_type: int
    query: str
    inputs: Dict[str, Any] = field(default_factory=dict)
    expected_keywords: List[str] = field(default_factory=list)
    required_sections: List[str] = field(default_factory=list)
    forbidden_keywords: List[str] = field(default_factory=list)
    min_length: int = 80
    max_length: Optional[int] = None
    rubric: str = ""
    tags: List[str] = field(default_factory=list)
    # 以下四项只在「生成物」路径上有值；从 source 构造时由 tags/rubric 推导。
    declared_markers: Optional[List[str]] = None
    skip_reason: Optional[str] = None
    judge_threshold: float = DEFAULT_JUDGE_THRESHOLD
    judge_params: List[str] = field(default_factory=lambda: list(_JUDGE_PARAMS_DEFAULT))

    # ---------------------------------------------------------------- 构造

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DifyEvalCase":
        """source（dify_cases.json）里的单条 case。"""
        workflow_type = int(data["workflow_type"])
        if workflow_type not in SUPPORTED_WORKFLOW_TYPES:
            raise ValueError(
                f"不支持的 Dify 评估工作流类型: {workflow_type}（用例 {data.get('id')}）；"
                "当前仅评估 type=1（JD 生成）、type=2（评分标准生成）和 type=3（简历评估）。"
            )
        return cls(
            id=str(data["id"]),
            name=str(data.get("name") or data["id"]),
            workflow_type=workflow_type,
            query=str(data["query"]),
            inputs=dict(data.get("inputs") or {}),
            expected_keywords=[str(i) for i in (data.get("expected_keywords") or [])],
            required_sections=[str(i) for i in (data.get("required_sections") or [])],
            forbidden_keywords=[str(i) for i in (data.get("forbidden_keywords") or [])],
            min_length=int(data.get("min_length") or 80),
            max_length=(int(data["max_length"]) if data.get("max_length") is not None else None),
            rubric=str(data.get("rubric") or ""),
            tags=[str(i) for i in (data.get("tags") or [])],
        )

    @classmethod
    def from_case_set_entry(cls, entry: Dict[str, Any]) -> "DifyEvalCase":
        """生成物里的单条 case（LLMTestCase 形态）。"""
        meta = entry.get("metadata") or {}
        dify = entry.get("dify") or {}
        judge = entry.get("judge") or {}
        skip = entry.get("skip")
        workflow_type = int(dify.get("workflow_type", meta.get("workflow_type", 1)))
        if workflow_type not in SUPPORTED_WORKFLOW_TYPES:
            raise ValueError(
                f"不支持的 Dify 评估工作流类型: {workflow_type}（用例 {entry.get('id')}）"
            )
        return cls(
            id=str(entry["id"]),
            name=str(entry.get("name") or meta.get("name") or entry["id"]),
            workflow_type=workflow_type,
            query=str(entry.get("input") or dify.get("query") or ""),
            inputs=dict(dify.get("inputs") or meta.get("inputs") or {}),
            expected_keywords=[str(i) for i in (meta.get("expected_keywords") or [])],
            required_sections=[str(i) for i in (meta.get("required_sections") or [])],
            forbidden_keywords=[str(i) for i in (meta.get("forbidden_keywords") or [])],
            min_length=int(meta.get("min_length") or 80),
            max_length=(int(meta["max_length"]) if meta.get("max_length") is not None else None),
            rubric=str(entry.get("rubric") or ""),
            tags=[str(i) for i in (meta.get("tags") or [])],
            declared_markers=[str(m) for m in entry["markers"]] if entry.get("markers") else None,
            skip_reason=(skip or {}).get("reason") if isinstance(skip, dict) else None,
            judge_threshold=float(judge.get("threshold", DEFAULT_JUDGE_THRESHOLD)),
            judge_params=[str(p) for p in (judge.get("params") or _JUDGE_PARAMS_DEFAULT)],
        )

    # ---------------------------------------------------------------- 属性

    @property
    def markers(self) -> List[str]:
        """该用例应注册的 pytest markers（含 live_dify）。"""
        if self.declared_markers:
            markers = [m for m in self.declared_markers if m in _MARKER_WHITELIST]
        else:
            markers = []
            for tag in self.tags:
                marker = _normalize_tag(tag)
                if marker in _MARKER_WHITELIST and marker not in markers:
                    markers.append(marker)
        # 每条用例天然需要真实 Dify，统一附 live_dify 作为套件身份/反选逃生口。
        if "live_dify" not in markers:
            markers.append("live_dify")
        return markers

    @property
    def is_pending_evaluator_ext(self) -> bool:
        return _PENDING_EVALUATOR_EXT_MARKER in self.markers

    def to_metadata(self) -> Dict[str, Any]:
        """写入 LLMTestCase.metadata，规则指标从这里读断言数据。"""
        return {
            "case_id": self.id,
            "name": self.name,
            "workflow_type": self.workflow_type,
            "inputs": dict(self.inputs),
            "expected_keywords": list(self.expected_keywords),
            "required_sections": list(self.required_sections),
            "forbidden_keywords": list(self.forbidden_keywords),
            "min_length": self.min_length,
            "max_length": self.max_length,
            "tags": list(self.tags),
        }

    def to_case_set_entry(self) -> Dict[str, Any]:
        """生成物里的形态：LLMTestCase 骨架 + 调用参数 + markers/skip/judge 声明。"""
        skip: Optional[Dict[str, str]] = None
        if self.is_pending_evaluator_ext:
            skip = {"reason": PENDING_SKIP_REASON, "source": _PENDING_EVALUATOR_EXT_MARKER}
        elif self.skip_reason:
            skip = {"reason": self.skip_reason}
        return {
            "id": self.id,
            "name": self.name,
            "input": self.query,
            "actual_output": "",  # 运行时由 Dify 返回填充
            "rubric": self.rubric,
            "dify": {
                "workflow_type": self.workflow_type,
                "inputs": dict(self.inputs),
                "query": self.query,
            },
            "metadata": self.to_metadata(),
            "markers": self.markers,
            "skip": skip,
            "judge": {
                "criteria_from": "rubric",
                "threshold": self.judge_threshold,
                "params": list(self.judge_params),
            },
        }


# ------------------------------------------------------------------ 路径

def default_cases_path() -> Path:
    """人工维护的用例基线。tests/dify_deepeval/… → backend/evals/dify_cases/…"""
    here = Path(__file__).resolve().parent
    return here.parents[1] / "evals" / "dify_cases" / "dify_cases.json"


def default_generated_cases_path() -> Path:
    """由 dify_cases.json 生成的 deepeval 用例集（套件实际消费的文件）。"""
    return default_cases_path().parent / "dify_deepeval_cases.json"


def source_sha256(path: Optional[Path] = None) -> str:
    path = path or default_cases_path()
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ------------------------------------------------------------------ 加载

def load_cases(path: Optional[Path] = None) -> List[DifyEvalCase]:
    """从 source（dify_cases.json 或目录下的 *.json）加载用例。"""
    if path is None:
        path = default_cases_path()
    path = Path(path)
    files = [path] if path.is_file() else sorted(path.glob("*.json"))
    if not files:
        raise FileNotFoundError(f"未找到 Dify 评估用例文件: {path}")
    cases: List[DifyEvalCase] = []
    for file_path in files:
        data = json.loads(file_path.read_text(encoding="utf-8"))
        raw_cases = data.get("cases") if isinstance(data, dict) else data
        if not isinstance(raw_cases, list):
            raise ValueError(f"评估文件格式错误（缺 cases 列表）: {file_path}")
        cases.extend(DifyEvalCase.from_dict(item) for item in raw_cases)
    return cases


def load_deepeval_cases(
    path: Optional[Path] = None, *, source_path: Optional[Path] = None
) -> List[DifyEvalCase]:
    """加载套件消费的用例集。

    优先读生成物；缺失或与 source 哈希不一致时，退回**内存里即时从 source 重建**并给出警告，
    这样套件永远按最新基线跑，不会静默用过期数据（漂移本身由 test_dify_case_set.py 判失败）。
    """
    case_set_path = Path(path) if path is not None else default_generated_cases_path()
    source_path = Path(source_path) if source_path is not None else default_cases_path()

    if case_set_path.exists():
        document = json.loads(case_set_path.read_text(encoding="utf-8"))
        stale_reason = _case_set_stale_reason(document, case_set_path, source_path)
        if stale_reason is None:
            return [DifyEvalCase.from_case_set_entry(item) for item in document["cases"]]
        import warnings

        warnings.warn(
            f"{case_set_path.name} {stale_reason}，本次改为按 {source_path.name} 现算用例；"
            "修复：uv run python scripts/gen_dify_deepeval_cases.py",
            stacklevel=2,
        )
    return build_cases_from_source(source_path)


def build_cases_from_source(source_path: Optional[Path] = None) -> List[DifyEvalCase]:
    return load_cases(source_path or default_cases_path())


def extract_answer(response: Any) -> str:
    """从 Dify blocking 响应中提取正文字符串（移植自旧 runner._extract_answer）。"""
    if isinstance(response, dict):
        if response.get("answer"):
            return str(response["answer"])
        data = response.get("data")
        if isinstance(data, dict) and data.get("answer"):
            return str(data["answer"])
        if response.get("text"):
            return str(response["text"])
        return json.dumps(response, ensure_ascii=False)
    return str(response)


def _case_set_stale_reason(
    document: Any, case_set_path: Path, source_path: Path
) -> Optional[str]:
    """返回过期原因；None 表示可用。"""
    if not isinstance(document, dict) or not isinstance(document.get("cases"), list):
        return f"不是合法的用例集文件（缺 cases 列表）: {case_set_path}"
    meta = document.get("_meta") or {}
    version = meta.get("schema_version")
    if version != CASE_SET_SCHEMA_VERSION:
        return f"schema_version={version}（当前 {CASE_SET_SCHEMA_VERSION}）"
    if not source_path.exists():
        return None  # 没有 source 可比，按生成物跑
    expected = source_sha256(source_path)
    recorded = meta.get("source_sha256")
    if recorded and recorded != expected:
        return f"与 {source_path.name} 已漂移（哈希不一致）"
    return None
