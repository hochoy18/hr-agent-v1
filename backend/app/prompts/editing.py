"""编辑链四宿主的 prompt 事实源(T7,Issue #8;登记见 catalog.py 的 editing.* 四户头)。

迁移前内联在 `app/agent/chains/editing.py` 的四段指令:
- `editing.jd_request_parse`(JD 修改请求解析,原 `_parse_jd_edit_request`)
- `editing.criteria_request_parse`(评分标准修改请求解析,原 `_parse_criteria_edit_request`)
- `editing.jd_rewrite`(JD 正文重写,原 `_rewrite_jd_content`)
- `editing.criteria_rewrite`(评分标准重写,原 `_rewrite_criteria_content`)

模板是原 f-string 的逐字骨架化(只迁移不改写,AC"行为零 diff"):用户消息与记忆块
(`{{memory_section}}` = 调用方 `_format_memory_for_prompt` 的整段成品,含
`fragments.memory_header`,ADR 0003 数据块不进 registry)、原正文/修改要求都是数据槽;
返回格式示例的 JSON 花括号是单括号字面,不与 `{{slot}}` 语法相撞。builder 惰性导入
catalog/loader 打破环(同 skill_email 先例),白名单未启用时字节与迁移前一致
(判据:scripts/prompt_render_diff.py 的 `editing.*` 键)。
"""
from __future__ import annotations

EDITING_JD_REQUEST_PARSE_USER = (
    "你是 HR Agent 的 JD 修改请求解析器。请严格返回 JSON，不要解释。\n"
    "字段：keyword, changes, title, department, location, salary_range, experience_level, education, job_type, skills。\n"
    "keyword 填用户用于定位 JD 的岗位名、地点、薪资、ID短码或序号，例如“前端”“AI产品经理”“长沙”“15K”“第一个”；没有则返回 null。\n"
    "changes 填用户明确提出的修改要求；如果用户只是说“帮我改改上次那个JD”但没有说明改什么，返回 null。\n"
    "如果用户明确要求修改薪资、地点、经验、学历、职位名称、部门、工作类型或技能，请同步填入对应结构化字段；未提到返回 null，skills 未提到返回 null。\n"
    "如果上一轮助手已经询问“你想具体改哪些内容”，当前用户消息通常就是 changes。\n"
    "{{memory_section}}当前用户消息：{{message}}\n"
    "返回格式：{\"keyword\":null,\"changes\":null,\"title\":null,\"department\":null,\"location\":null,\"salary_range\":null,\"experience_level\":null,\"education\":null,\"job_type\":null,\"skills\":null}"
)

EDITING_CRITERIA_REQUEST_PARSE_USER = (
    "你是 HR Agent 的评分标准修改请求解析器。请严格返回 JSON，不要解释。\n"
    "字段：keyword, changes。\n"
    "keyword 填用户用于定位评分标准的岗位名或关键词，例如“前端”“AI产品经理”；没有则返回 null。\n"
    "changes 填用户明确提出的评分标准修改要求；如果用户只是说“帮我改改评分标准”但没有说明改什么，返回 null。\n"
    "如果上一轮助手已经询问“你想具体改哪些评分规则”，当前用户消息通常就是 changes。\n"
    "{{memory_section}}当前用户消息：{{message}}\n"
    "返回格式：{\"keyword\":null,\"changes\":null}"
)

EDITING_JD_REWRITE_USER = (
    "你是专业招聘 JD 编辑器。请在保留原 JD 结构和没有被要求修改的信息的前提下，"
    "只根据用户修改要求输出修改后的完整 JD 正文。\n"
    "不要输出解释、差异说明或 Markdown 代码块。\n\n"
    "原 JD：\n{{original_content}}\n\n"
    "用户修改要求：\n{{edit_instructions}}"
)

EDITING_CRITERIA_REWRITE_USER = (
    "你是专业简历评分标准编辑器。请在保留原评分标准结构和未被要求修改的信息的前提下，"
    "只根据用户修改要求输出修改后的完整评分标准正文。\n"
    "如果涉及分值调整，请保持总分口径清晰，并同步调整相关维度描述，避免分值前后矛盾。\n"
    "不要输出解释、差异说明或 Markdown 代码块。\n\n"
    "原评分标准：\n{{original_content}}\n\n"
    "用户修改要求：\n{{edit_instructions}}"
)


def build_jd_request_parse_prompt(memory_section: str, message: str) -> str:
    from app.prompts.catalog import EDITING_JD_REQUEST_PARSE
    from app.prompts.loader import load_prompt, message_text_safe

    return message_text_safe(
        load_prompt(EDITING_JD_REQUEST_PARSE),
        {"memory_section": memory_section, "message": message},
        role="user",
    )


def build_criteria_request_parse_prompt(memory_section: str, message: str) -> str:
    from app.prompts.catalog import EDITING_CRITERIA_REQUEST_PARSE
    from app.prompts.loader import load_prompt, message_text_safe

    return message_text_safe(
        load_prompt(EDITING_CRITERIA_REQUEST_PARSE),
        {"memory_section": memory_section, "message": message},
        role="user",
    )


def build_jd_rewrite_prompt(original_content: str, edit_instructions: str) -> str:
    from app.prompts.catalog import EDITING_JD_REWRITE
    from app.prompts.loader import load_prompt, message_text_safe

    return message_text_safe(
        load_prompt(EDITING_JD_REWRITE),
        {"original_content": original_content, "edit_instructions": edit_instructions},
        role="user",
    )


def build_criteria_rewrite_prompt(original_content: str, edit_instructions: str) -> str:
    from app.prompts.catalog import EDITING_CRITERIA_REWRITE
    from app.prompts.loader import load_prompt, message_text_safe

    return message_text_safe(
        load_prompt(EDITING_CRITERIA_REWRITE),
        {"original_content": original_content, "edit_instructions": edit_instructions},
        role="user",
    )
