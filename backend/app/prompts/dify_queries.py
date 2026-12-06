"""代码侧发给 Dify 工作流的 query 骨架(Phase 0 合并,原 2 套)。

- 原 `AgentService._build_jd_query` / `_build_scoring_criteria_query`(agent 链,
  app/agent/chains/resources.py)
- 原 `hr_workflows.py` generate-jd / generate-scoring-criteria 端点内联(REST 面)

措辞取舍:取 agent 链版——它是当前主演进路径,且评分标准句式与产品口径一致
("总分100分",而端点旧版的固定权重 40/30/15/15 与远端 scoring-criteria 配置、
评估链的 total_score 口径冲突)。被舍弃的端点文案(含维度百分比)记录在
docs/prompt-inventory.md。招聘需求文本、JD 全文等数据块与各标签字段值由调用方
传入,本模块只承载指令骨架与"标签：值"行的排布规则。

T7 起两骨架进 registry(``jd.generate_query`` / ``criteria.generate_query``):
builder 签名不变、经 loader 三级解析取模板渲染(惰性导入打破 catalog↔本模块环,
同 skill_email 先例)。**agent 链与 REST 端点共用这两个 builder,同名注册只挂一个
户头**——发给 Dify 的代码侧文本由此纳入治理,平台侧 prompt 维持边界(Issue #8 AC2)。
"""
from __future__ import annotations

from typing import Mapping, Optional

JD_GENERATE_QUERY_USER = (
    "请基于以下招聘需求生成一份专业、完整、适合发布的中文岗位JD：{{requirements}}{{label_lines}}"
)

CRITERIA_GENERATE_QUERY_USER = (
    "请基于以下JD内容，生成简历初筛评分标准，总分100分。\n\n"
    "{{jd_content}}\n\n"
    "请包含技能匹配、工作经验、教育背景、项目经验、加分项和淘汰项，并给出可操作的分值区间。{{label_lines}}"
)


def _label_lines(fields: Mapping[str, Optional[str]]) -> list[str]:
    """按传入顺序输出非空的"标签：值"行(两 query 共用的排布规则)。"""
    return [f"{label}：{value}" for label, value in fields.items() if value]


def _label_block(lines: list[str]) -> str:
    """标签行整段走 {{label_lines}} 数据块槽:有则前导一个 \n,无则空串——
    与原 "\n".join(parts) 逐字节等价(模板无分支,ADR 0003)。"""
    return ("\n" + "\n".join(lines)) if lines else ""


def build_jd_query(requirements_text: str, fields: Mapping[str, Optional[str]]) -> str:
    """岗位 JD 生成 query;fields 为按序去空后的"标签：值"字段。"""
    from app.prompts.catalog import JD_GENERATE_QUERY
    from app.prompts.loader import load_prompt, message_text_safe

    return message_text_safe(
        load_prompt(JD_GENERATE_QUERY),
        {
            "requirements": requirements_text,
            "label_lines": _label_block(_label_lines(fields)),
        },
        role="user",
    )


def build_scoring_criteria_query(jd_content: str, fields: Optional[Mapping[str, Optional[str]]] = None) -> str:
    """简历评分标准生成 query;jd_content 是数据块,fields 为可选补充标签行。"""
    from app.prompts.catalog import CRITERIA_GENERATE_QUERY
    from app.prompts.loader import load_prompt, message_text_safe

    return message_text_safe(
        load_prompt(CRITERIA_GENERATE_QUERY),
        {
            "jd_content": jd_content,
            "label_lines": _label_block(_label_lines(fields or {})),
        },
        role="user",
    )
