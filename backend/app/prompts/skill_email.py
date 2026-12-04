"""邮件草稿 prompt 的单一宿主定义(Phase 0 合并,原 2 处双胞胎)。

- 原 `AgentService._build_skill_email_draft_prompt`(流式路径)
- 原 `skills/hr-agent-email/scripts/email_workflow.py` 内联(非流式/兜底路径)

措辞取舍:取 skill 脚本版——它是主生成路径且约束是超集("你是专业 HR"角色句、
主题/正文结构提示、"不要把具体的面试题目发给候选人"防泄漏条款);core 流式路径
由此对齐获得这些约束,差异记录见 docs/prompt-inventory.md。
`skill_markdown`(SKILL.md 注入)与记忆内容是数据块,指令骨架仅此一处。
"""
from __future__ import annotations

from app.prompts.fragments import build_memory_section


def build_skill_email_draft_prompt(message: str, memory_context: str, skill_markdown: str) -> str:
    memory_block = f"{build_memory_section(memory_context)}\n" if memory_context else ""
    return (
        "你正在执行 hr-agent-email skill。请先遵循下面的 SKILL.md 工作流，再完成当前任务。\n\n"
        f"{skill_markdown}\n\n"
        "当前执行阶段：draft phase。\n"
        "你是专业 HR。请根据 skill 工作流生成一封中文候选人邮件草稿。\n"
        "请优先按以下结构输出：\n"
        "主题：...\n"
        "\n"
        "正文：\n"
        "要求：包含主题、称呼、正文、下一步动作、署名占位；如果关键信息缺失，用【待补充】标注，不要编造具体时间地点。不要把具体的面试题目发给候选人\n"
        f"{memory_block}"
        f"用户需求：{message}"
    )
