"""共享指令片段(术语:片段/fragment)。

只为"确实复用且已发生措辞漂移"的文本设立(ADR 0003)。当前唯一条目
`fragments.memory_header`:历史对话记忆注入前缀,原在 routing_agent、chat_agent(×2)、
AgentService 记忆辅助函数共 4 处漂移(两种句式),Phase 0 收敛到这里;
T3 起 `build_memory_section` 经 loader 三级解析取头句——**片段文本本身可版本化、
可回滚**,各宿主(routing/chat/编辑/面试/email)组合方式不变,宿主模板留
``{{memory_section}}`` 槽承载渲染成品。

措辞取舍:保留"仅用于理解上下文和指代,不要逐字复述"版(原 `_format_memory_for_prompt`)——
它约束更完整(防复述),且面试/编辑/解析链的渲染文本因此字节不变;
routing_agent / chat_agent 原"供理解当前消息参考"版被替换。
"""

MEMORY_HEADER = "历史对话记忆（仅用于理解上下文和指代，不要逐字复述）："


def build_memory_section(memory_context: str) -> str:
    """记忆注入前缀块:片段头句(registry→缓存→兜底常量,ADR 0002) + 换行 + 记忆原文;
    无记忆时返回空串。

    头句走 `render_text_safe`:白名单未启用时直接取本模块常量(与迁移前字节一致);
    registry 版被改出槽位等形状不符时 WARNING 回退,绝不打到业务。记忆原文是数据块,
    永远由调用方传入,不进 registry(ADR 0003)。

    宿主 prompt 自行决定尾随空白(SystemMessage 直接取本串,
    拼进长 prompt 的调用方按各自形状补 \\n)。
    """
    if not memory_context:
        return ""
    # 惰性导入:catalog 顶层 import 本模块,loader 又依赖 catalog——函数内取用打破环。
    from app.prompts.catalog import FRAGMENTS_MEMORY_HEADER
    from app.prompts.loader import load_prompt, render_text_safe

    header = render_text_safe(load_prompt(FRAGMENTS_MEMORY_HEADER))
    return f"{header}\n{memory_context}"


def format_memory_for_prompt(memory_context: str) -> str:
    """拼进长 prompt 的整段记忆块(「块 + 空行」形状):无记忆返回空串。

    单一实现——core.py 的 `_format_memory_for_prompt`(薄委托,面试/编辑链
    渲染字节不变)与票 #38 的 RequirementParser 共用,杜绝双份实现漂移
    (票载「禁止复制」条款;块本体同样源自 `build_memory_section`)。
    """
    section = build_memory_section(memory_context)
    return f"{section}\n\n" if section else ""
