"""代码侧发给 Dify 工作流的 query 骨架(Phase 0 合并,原 2 套)。

- 原 `AgentService._build_jd_query` / `_build_scoring_criteria_query`(agent 链,
  app/agent/chains/resources.py)
- 原 `hr_workflows.py` generate-jd / generate-scoring-criteria 端点内联(REST 面)

措辞取舍:取 agent 链版——它是当前主演进路径,且评分标准句式与产品口径一致
("总分100分",而端点旧版的固定权重 40/30/15/15 与远端 scoring-criteria 配置、
评估链的 total_score 口径冲突)。被舍弃的端点文案(含维度百分比)记录在
docs/prompt-inventory.md。招聘需求文本、JD 全文等数据块与各标签字段值由调用方
传入,本模块只承载指令骨架与"标签：值"行的排布规则。
"""
from __future__ import annotations

from typing import Mapping, Optional


def _label_lines(fields: Mapping[str, Optional[str]]) -> list[str]:
    """按传入顺序输出非空的"标签：值"行(两 query 共用的排布规则)。"""
    return [f"{label}：{value}" for label, value in fields.items() if value]


def build_jd_query(requirements_text: str, fields: Mapping[str, Optional[str]]) -> str:
    """岗位 JD 生成 query;fields 为按序去空后的"标签：值"字段。"""
    parts = [f"请基于以下招聘需求生成一份专业、完整、适合发布的中文岗位JD：{requirements_text}"]
    parts.extend(_label_lines(fields))
    return "\n".join(parts)


def build_scoring_criteria_query(jd_content: str, fields: Optional[Mapping[str, Optional[str]]] = None) -> str:
    """简历评分标准生成 query;jd_content 是数据块,fields 为可选补充标签行。"""
    parts = [
        "请基于以下JD内容，生成简历初筛评分标准，总分100分。\n",
        f"{jd_content}\n",
        "请包含技能匹配、工作经验、教育背景、项目经验、加分项和淘汰项，并给出可操作的分值区间。",
    ]
    if fields:
        parts.extend(_label_lines(fields))
    return "\n".join(parts)
