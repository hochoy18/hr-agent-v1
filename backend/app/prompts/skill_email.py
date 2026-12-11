"""邮件草稿 prompt 的单一宿主定义(Phase 0 合并,原 2 处双胞胎)。

- 原 `AgentService._build_skill_email_draft_prompt`(流式路径)
- 原 `skills/hr-agent-email/scripts/email_workflow.py` 内联(非流式/兜底路径)

措辞取舍:取 skill 脚本版——它是主生成路径且约束是超集("你是专业 HR"角色句、
主题/正文结构提示、"不要把具体的面试题目发给候选人"防泄漏条款);core 流式路径
由此对齐获得这些约束,差异记录见 docs/prompt-inventory.md。
`skill_markdown`(SKILL.md 注入)与记忆内容是数据块,指令骨架仅此一处。

T8 起宿主模板进 registry(``email.skill_draft``):SKILL.md 全文经
``{{skill_markdown}}`` 数据块槽注入,**永远不进注册表**(ADR 0003,AC3);
builder 签名不变,经 loader 三级解析取模板、按守卫渲染(白名单未启用时
字节与迁移前一致,判据见 prompt_render_diff 的 `email_*` 键)。惰性导入
打破 catalog↔本模块环(同 fragments.build_memory_section 先例)。
"""
from __future__ import annotations

from app.prompts.fragments import build_memory_section

# 宿主模板(email.skill_draft 的事实源):原 builder 内联字面逐字骨架化——
# 记忆块换 {{memory_section}}(builder 短路后的成品整段填槽,无记忆时空串,
# 模板无分支)、SKILL.md 换 {{skill_markdown}}、用户需求换 {{message}}。
# _EMAIL_LEAD 判据(仅本文件可出现"请先遵循下面的 SKILL.md 工作流")由本常量持有。
EMAIL_SKILL_DRAFT_USER = (
    "你正在执行 hr-agent-email skill。请先遵循下面的 SKILL.md 工作流，再完成当前任务。\n\n"
    "{{skill_markdown}}\n\n"
    "当前执行阶段：draft phase。\n"
    "你是专业 HR。请根据 skill 工作流生成一封中文候选人邮件草稿。\n"
    "请优先按以下结构输出：\n"
    "主题：...\n"
    "\n"
    "正文：\n"
    "要求：包含主题、称呼、正文、下一步动作、署名占位；如果关键信息缺失，用【待补充】标注，不要编造具体时间地点。不要把具体的面试题目发给候选人\n"
    "{{memory_section}}用户需求：{{message}}"
)


def build_skill_email_draft_prompt(message: str, memory_context: str, skill_markdown: str) -> str:
    from app.prompts.catalog import EMAIL_SKILL_DRAFT
    from app.prompts.loader import load_prompt, message_text_safe

    memory_block = f"{build_memory_section(memory_context)}\n" if memory_context else ""
    return message_text_safe(
        load_prompt(EMAIL_SKILL_DRAFT),
        {
            "skill_markdown": skill_markdown,
            "memory_section": memory_block,
            "message": message,
        },
        role="user",
    )
