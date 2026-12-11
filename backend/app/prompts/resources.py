"""资源链宿主的 prompt 事实源(T7,Issue #8;登记见 catalog.py)。

- `resources.delete_request_parse`:删除请求解析(迁移前内联在
  `app/agent/chains/resources.py` `_parse_delete_request`)。
- `jd.parse_requirements`:招聘需求结构化提取(迁移前内联在同文件
  `_parse_requirements`)——它是 jd 生成 wf1 的第一段,名字按 `<分组>.<角色>`
  归 `jd` 分组(resources.py 只是迁移前的代码位置,不决定资产分组);
  与端点遗留 `endpoint.requirements_parse`(措辞不同)的近重复已在 T9 归一:wf1 端点改走本宿主 builder(无记忆,`{{memory_section}}`
  填空串),旧文案退出端点文件(取舍记录见 docs/prompt-inventory.md T9 节)。

模板为原 f-string 逐字骨架化(只迁移不改写):用户消息、需求文本、记忆块
(`{{memory_section}}` = 调用方 `_format_memory_for_prompt` 整段成品)都是数据槽;
返回格式示例的 JSON 单括号字面保留。builder 惰性导入打破 catalog↔本模块环
(同 skill_email 先例);关闭态字节判据见 scripts/prompt_render_diff.py 的
`resources.*`/`jd.parse_requirements.*` 键。
"""
from __future__ import annotations

RESOURCES_DELETE_REQUEST_PARSE_USER = (
    "你是 HR Agent 的删除请求解析器。请从用户消息中识别要删除的招聘资源，并严格返回 JSON，不要解释。\n"
    "resource_type 只能是 jd、resume、interview、exam、unknown。\n"
    "含义：\n"
    "- jd：JD、岗位、职位、职位描述、招聘需求、岗位说明书。\n"
    "- resume：简历、候选人、简历评分/筛选记录。\n"
    "- interview：面试方案、面试计划、面试安排。\n"
    "- exam：试卷、考试、笔试题、测评题。\n"
    "keyword 填用户用于定位目标的名称/关键词，例如“AI训练师”“产品经理”“张三”“Java基础”。不要包含“删除、帮我、JD、岗位、试卷”等动作词或类型词，也不要包含“一个、某个、一条”等量词；用户没有给出具体名称时 keyword 返回空字符串。\n"
    "context_reference 表示用户是否用“这个/这份/这条/该/刚才/刚生成的/上一个/它”等指代最近生成的产物。\n"
    "latest 为用户是否表达最新/刚才/上一个/最近。\n"
    "delete_all 为用户是否明确表达全部/所有/都删。\n"
    "confirm_context_low_scores 表示用户是否在上文低分候选人确认后，明确说“确认删除这些低分候选人/确认删除不合格简历”。\n"
    "如果资源类型不明确，resource_type 返回 unknown。\n"
    "返回格式：{\"resource_type\":\"jd|resume|interview|exam|unknown\",\"keyword\":\"...\",\"context_reference\":false,\"latest\":false,\"delete_all\":false,\"confirm_context_low_scores\":false}\n\n"
    "用户消息：{{message}}"
)

JD_PARSE_REQUIREMENTS_USER = (
    "你是招聘助手。请从用户需求中提取结构化字段，并严格返回 JSON，不要解释。\n"
    "字段：job_title, department, location, salary, experience, education, job_type, skills, benefits, additional_requirements。\n"
    "优先结合历史对话记忆理解“继续、这个岗位、刚才”等指代；仍未明确的信息返回 null。\n"
    "只提取用户或历史对话中明确提到的信息；未提到的字段必须返回 null，skills/benefits 未提到时返回 []，不要自行推断默认值。\n"
    "additional_requirements 只填写用户明确提出的额外岗位要求、加分项、福利或特殊约束；不要填入历史对话原文、当前用户原句或已结构化到其他字段的信息。\n"
    "{{memory_section}}用户需求：{{text}}"
)


def build_delete_request_parse_prompt(message: str) -> str:
    from app.prompts.catalog import RESOURCES_DELETE_REQUEST_PARSE
    from app.prompts.loader import load_prompt, message_text_safe

    return message_text_safe(
        load_prompt(RESOURCES_DELETE_REQUEST_PARSE),
        {"message": message},
        role="user",
    )


def build_jd_parse_requirements_prompt(memory_section: str, text: str) -> str:
    from app.prompts.catalog import JD_PARSE_REQUIREMENTS
    from app.prompts.loader import load_prompt, message_text_safe

    return message_text_safe(
        load_prompt(JD_PARSE_REQUIREMENTS),
        {"memory_section": memory_section, "text": text},
        role="user",
    )
