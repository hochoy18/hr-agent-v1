"""共享指令片段(术语:片段/fragment)。

只为"确实复用且已发生措辞漂移"的文本设立(ADR 0003)。当前唯一条目
`fragments.memory_header`:历史对话记忆注入前缀,原在 routing_agent、chat_agent(×2)、
AgentService 记忆辅助函数共 4 处漂移(两种句式),Phase 0 收敛到这里。

措辞取舍:保留"仅用于理解上下文和指代,不要逐字复述"版(原 `_format_memory_for_prompt`)——
它约束更完整(防复述),且面试/编辑/解析链的渲染文本因此字节不变;
routing_agent / chat_agent 原"供理解当前消息参考"版被替换。
"""

MEMORY_HEADER = "历史对话记忆（仅用于理解上下文和指代，不要逐字复述）："


def build_memory_section(memory_context: str) -> str:
    """记忆注入前缀块:头句 + 换行 + 记忆原文;无记忆时返回空串。

    宿主 prompt 自行决定尾随空白(SystemMessage 直接取本串,
    拼进长 prompt 的调用方按各自形状补 \\n)。
    """
    if not memory_context:
        return ""
    return f"{MEMORY_HEADER}\n{memory_context}"
