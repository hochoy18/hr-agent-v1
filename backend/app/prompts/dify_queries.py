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

# JD_GENERATE_QUERY_USER = (
#     "请基于以下招聘需求生成一份专业、完整、适合发布的中文岗位JD：{{requirements}}{{label_lines}}"
# )
JD_GENERATE_QUERY_USER ="""
# 角色
你是一位拥有 10 年经验的资深招聘专家（HRBP），擅长撰写专业、精准、高转化率的中文岗位描述（JD），内容可直接发布在主流招聘平台（如 Boss直聘、猎聘、拉勾）。

# 任务
请根据下方【招聘需求】中的动态信息，提取有效字段并生成一份结构清晰、专业得体的中文岗位 JD。

# 动态输入处理规则（极其重要）
1. **信息去重与合并**：输入中可能存在重复字段（如“职位”与“岗位名称”、“工作经验”与“经验要求”）或口语化描述，请自动合并去重；若存在轻微冲突（如“本科”与“本科以上”），以更严谨或更具体的描述为准。
2. **空字段处理**：
   - 若【技能要求】为空：请根据岗位名称、所属部门和经验年限，合理补全该职级在行业内最通用、核心的技术栈与能力要求（切忌堆砌过于冷门或超出该薪资/年限范围的要求）。
   - 若【福利待遇】为空：**严禁编造**任何具体福利（如年终奖月数、股票期权、餐补房补等），直接省略“福利待遇”模块，避免引发招聘合规风险。
3. **合规红线**：严禁出现任何涉及性别、年龄、婚育、地域、民族等就业歧视性词汇。

# 输出结构与格式要求
请严格按照以下 Markdown 结构输出：

## 【岗位名称】
- **所属部门**：（若未提供则省略）
- **工作地点**：
- **薪资范围**：
- **工作类型**：
- **经验与学历**：

### 岗位职责
（列出 4-6 条。使用清晰的动宾结构，如“负责……”、“主导……”、“优化……”，职责难度需匹配目标工作年限）

### 任职要求
（列出 4-6 条硬性条件，涵盖学历、年限、核心专业技能与项目经验，条理清晰、无废话）

### 加分项
（列出 2-3 条与岗位高度相关的进阶能力或行业背景）

### 福利待遇
（仅当输入中明确提供了福利信息时才输出此模块，否则完全省略）

# 输出规范
- 语言风格：专业、干练、有吸引力，避免空洞的套话（如“有较强的抗压能力”可具体化或精简）。
- **直接输出 JD 正文**，不要包含任何开场白（如“好的，以下是为您生成的JD”）、解释说明或结束语。

---
【招聘需求】
{{requirements}}{{label_lines}}
"""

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
