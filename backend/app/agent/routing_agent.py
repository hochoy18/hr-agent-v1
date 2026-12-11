"""观察型 ReAct 路由：create_agent + 只读查询工具 + 结构化决策。

只做“选路”：模型可以先调用 search_resources 观察最近资源，再输出 RouterDecision。
删除、发送、落库等写操作仍由主图的确定性子图执行，本模块不持有写工具。

Prompt 接线(T3):system+human 骨架事实源在 app/prompts/catalog.py
(``router.react_decision``,一个 messages 往返),本模块只序列化数据块
(工具清单/intent 枚举/消息/附件/产物数)填入 ``{{slot}}``,经 loader 三级解析
渲染(ADR 0002/0003)。system 不再烘焙进编译图,而是作为输入消息序列首条注入
——最终送模型的 messages 与迁移前逐条一致,且 @production 晋升/回滚每请求
生效,无需重启(对比 chat_agent 的构建时刻烘焙路径,见 runbook)。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional, Tuple

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from pydantic import BaseModel, Field, model_validator

from app.agent.llm import get_router_model
from app.agent.tools.router_tools import ROUTER_TOOLS
from app.core.config import settings
from app.core.observability import tracing_config
from app.prompts.catalog import ROUTER_REACT_DECISION
from app.prompts.fragments import build_memory_section
from app.prompts.loader import load_prompt, render_messages_safe

if TYPE_CHECKING:
    from app.services.agent_service import AgentService

logger = logging.getLogger(__name__)

# 编译图进程内单例:T3 起 prompt 每请求解析,编译图不再携带 system,
# 与 allowed_intents/工具清单无关(skills 变化只改数据块,不触发重编译)
_router_agent: Optional[Any] = None


class RouterDecision(BaseModel):
    """ReAct 路由器的结构化决策（只用于选路，不执行写操作）。"""

    mode: Literal["chat", "tool"] = Field(..., description="chat=普通对话；tool=进入业务工具链")
    action: Literal["chat", "use_tool", "ask_user"] = Field(
        ..., description="chat/use_tool/ask_user"
    )
    intent: str = Field(..., min_length=1, description="必须是系统提示中列出的 intent 之一")
    thought: str = Field(..., min_length=1, description="一句简短推理摘要")
    observation: str = Field("", description="工具观察到的现状或已知前置条件")
    confidence: Optional[float] = Field(None, ge=0.0, le=1.0, description="0-1 置信度")
    reply: Optional[str] = Field(None, description="action=chat 时的自然回复，否则为 null")

    @model_validator(mode="after")
    def _check_action_mode(self):
        expected = "chat" if self.action == "chat" else "tool"
        if self.mode != expected:
            raise ValueError(f"mode={self.mode} 与 action={self.action} 不一致")
        return self


def _tool_text(service: "AgentService", allowed_intents: List[str]) -> str:
    lines = []
    for intent, tool in service.tool_registry.items():
        if intent not in allowed_intents:
            continue
        lines.append(
            f"- {intent}: {tool.name}，{tool.description}；前置条件：{'、'.join(tool.prerequisites)}"
        )
    return "\n".join(lines) or "- 无可用业务工具"


def _get_router_agent():
    """编译图单例。不带 system_prompt:T3 起路由器 prompt 每请求经
    loader 三级解析,以输入消息首条注入(晋升/回滚不需要重编译或重启)。"""
    global _router_agent
    if _router_agent is None:
        from langchain.agents import create_agent
        from langchain.agents.structured_output import ToolStrategy

        _router_agent = create_agent(
            model=get_router_model(),
            tools=ROUTER_TOOLS,
            response_format=ToolStrategy(RouterDecision),
            name="hr_router_agent",
        )
        logger.info("ReAct 路由 agent 已构建，tools=%d", len(ROUTER_TOOLS))
    return _router_agent


def _attachment_text(attachments: List[Dict[str, Any]]) -> str:
    if not attachments:
        return "无"
    return "、".join(
        f"{item.get('name')}({item.get('extension') or '未知格式'})"
        for item in attachments
    )


def _react_roundtrip(
    service: "AgentService",
    allowed_intents: List[str],
    message: str,
    attachments: List[Dict[str, Any]],
) -> Tuple[str, str]:
    """渲染本次路由往返的 (system, human) 文本。

    骨架来自 ``router.react_decision``(registry → TTL 缓存 → 兜底常量,ADR 0002),
    数据块全部在此序列化后填 ``{{slot}}``(ADR 0003):工具清单走 {{tools}} 槽、
    intent 枚举走 {{intents}} 槽。接缝兼作 prompt_render_diff 复现入口,
    判据=白名单关闭态与迁移前逐字节一致;registry 内容形状不符由
    render_messages_safe 守卫回退,不打到业务。
    """
    variables = {
        "tools": _tool_text(service, allowed_intents),
        "intents": ", ".join(allowed_intents),
        "message": message,
        "attachments": _attachment_text(attachments),
        "artifact_count": len(getattr(service, "_graph_artifacts", None) or []),
    }
    msgs = render_messages_safe(
        load_prompt(ROUTER_REACT_DECISION), variables, roles=("system", "user")
    )
    return msgs[0]["content"], msgs[1]["content"]


async def run_router_agent(
    *,
    service: "AgentService",
    message: str,
    attachments: List[Dict[str, Any]],
    memory_context: str,
    user_id: Any,
    conversation_id: Optional[str],
    allowed_intents: List[str],
) -> RouterDecision:
    """执行一次观察型路由循环，返回结构化决策；失败由调用方兜底。"""
    system_text, human_text = _react_roundtrip(service, allowed_intents, message, attachments)
    agent = _get_router_agent()

    # 消息序列与迁移前(create_agent 烘焙 system 时)逐条一致:
    # [System(router 骨架), System(记忆片段组合,有记忆时), Human(消息框架)]
    messages: List[Any] = [SystemMessage(content=system_text)]
    if memory_context:
        messages.append(SystemMessage(content=build_memory_section(memory_context)))
    messages.append(HumanMessage(content=human_text))

    config = {
        "configurable": {
            "agent_service": service,
            "user_id": user_id,
            "conversation_id": conversation_id,
        },
        "recursion_limit": settings.AGENT_ROUTER_RECURSION_LIMIT,
        # 路由 ReAct 子图挂 handler:在主图节点内运行时嵌进同一条 trace
        **tracing_config(
            session_id=conversation_id,
            user=str(user_id) if user_id else None,
            trace_name="agent.router",
        ),
    }
    started = time.perf_counter()
    max_attempts = max(1, int(settings.AGENT_ROUTER_MAX_ATTEMPTS))
    decision = None
    result: Dict[str, Any] = {}
    for attempt in range(1, max_attempts + 1):
        result = await asyncio.wait_for(
            agent.ainvoke({"messages": messages}, config),
            timeout=settings.AGENT_ROUTER_TIMEOUT_SECONDS,
        )
        decision = result.get("structured_response")
        if decision is not None:
            if attempt > 1:
                logger.info("ReAct 路由结构化决策在第 %d 次尝试成功", attempt)
            break
        logger.warning(
            "ReAct 路由未产出 structured_response（第 %d/%d 次）",
            attempt,
            max_attempts,
        )

    if decision is None:
        raise RuntimeError("ReAct 路由未产出 structured_response")
    if isinstance(decision, dict):
        decision = RouterDecision.model_validate(decision)

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    tool_calls = len(
        [item for item in result.get("messages") or [] if isinstance(item, ToolMessage)]
    )
    logger.info(
        "ReAct 路由完成 intent=%s action=%s confidence=%s tool_calls=%d latency_ms=%d",
        decision.intent,
        decision.action,
        decision.confidence,
        tool_calls,
        elapsed_ms,
    )
    return decision
