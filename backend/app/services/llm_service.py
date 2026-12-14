"""
通用 LLM 调用服务：
    封装 OpenAI 兼容客户端，提供普通回复、流式回复、生成embedding、文本摘要、生成建议等能力。
    其他服务不直接拼LLM API，而是通过它统一调用。
"""
import logging
import httpx
import asyncio
import openai
from typing import List, Dict, Any, Optional, AsyncGenerator
# 移除了LangChain导入以避免兼容性问题

from app.core.config import settings
from app.core.observability import (
    set_span_outputs,
    trace_embedding,
    traced_generation,
    usage_from_openai,
)
from app.prompts.catalog import (
    GLOBAL_CONTEXT_WRAP,
    GLOBAL_SUGGESTIONS,
    GLOBAL_SYSTEM,
    GLOBAL_SYSTEM_TEXT,
)
from app.prompts.loader import load_prompt, message_text_safe, system_prompt_text

logger = logging.getLogger(__name__)


def _build_context_message(context: str, message: str) -> str:
    """上下文包装句(宿主 ``global.context_wrap``,T9):generate/stream 两处双写
    合并到这里,骨架指令经 registry→缓存→兜底三级解析(ADR 0002)。"""
    return message_text_safe(
        load_prompt(GLOBAL_CONTEXT_WRAP),
        {"context": context, "message": message},
        role="user",
    )


def _build_suggestions_prompt(query: str, context: str) -> str:
    """追问建议指令(宿主 ``global.suggestions``,T9)。"""
    return message_text_safe(
        load_prompt(GLOBAL_SUGGESTIONS),
        {"query": query, "context": context},
        role="user",
    )


class LLMService:
    """LLM交互服务。

    本类已冻结（ADR-0006）：新调用走 `app/services/llm/client.py`（LLMClient，chat 族
    唯一出口），不要再在此类加方法；存量 chat 调用点按"动到才迁"收缩，
    对账口径见 tests/llm_call_whitelist.json 钉测。
    """

    def __init__(self):
        # 使用配置的 chat endpoint 初始化OpenAI客户端（网关优先，见 settings.chat_endpoint）
        llm_api_key, llm_base_url, self.llm_model = settings.chat_endpoint
        self.client = openai.AsyncOpenAI(api_key=llm_api_key, base_url=llm_base_url)
        if settings.GATEWAY_BASE_URL:
            logger.info(
                "LLMService chat 走 AI 网关路径: base_url=%s endpoint=%s",
                llm_base_url, self.llm_model,
            )

        # 对于嵌入，我们将使用自定义实现，因为我们有不同的API
        self.embedding_api_key = settings.EMBEDDING_API_KEY or settings.LLM_API_KEY
        self.embedding_base_url = settings.EMBEDDING_BASE_URL or 'https://dashscope.aliyuncs.com/compatible-mode/v1'
        self.embedding_model = settings.EMBEDDING_MODEL or 'text-embedding-v1'

        # 嵌入配置只在真正调用 generate_embedding 时使用，初始化聊天模型时不输出 info 日志，避免误以为 Agent 规划调用了向量模型。
        logger.debug(f"Embedding config - Base URL: {self.embedding_base_url}")
        logger.debug(f"Embedding config - Model: {self.embedding_model}")

        # HR Agent 当前产品能力提示（global.system）：事实源常量在 app/prompts/catalog.py。
        # 本属性是兜底常量镜像（ADR 0002）；请求实际生效的文本由 _resolve_system_prompt
        # 按 registry → TTL 缓存 → 兜底常量解析，白名单未启用时与迁移前字节一致。
        self.system_prompt = GLOBAL_SYSTEM_TEXT

    def _resolve_system_prompt(self) -> str:
        """本次请求的默认 system 文本：三级解析（ADR 0002），失联回退不抛错。"""
        return system_prompt_text(GLOBAL_SYSTEM)

    async def generate_response(
        self,
        message: str,
        conversation_history: List[Dict[str, str]] = None,
        context: Optional[str] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
    ) -> str:
        """
        使用聊天模型生成响应

        model/temperature 可覆盖默认值（如路由决策用 qwen-turbo + 低温度）。
        """
        try:
            messages = [{"role": "system", "content": self._resolve_system_prompt()}]

            # 添加对话历史
            if conversation_history:
                for msg in conversation_history[-10:]:  # 保留最后10条消息
                    messages.append({"role": msg["role"], "content": msg["content"]})

            # 如有提供，添加上下文（包装句宿主 global.context_wrap，T9；无上下文
            # 直通原句的短路留在调用方）
            if context:
                messages.append({
                    "role": "user",
                    "content": _build_context_message(context, message),
                })
            else:
                messages.append({"role": "user", "content": message})

            with traced_generation(
                "llm.generate_response", model=model or self.llm_model, inputs=messages
            ) as span:
                response = await self.client.chat.completions.create(
                    model=model or self.llm_model,
                    messages=messages,
                    temperature=0.7 if temperature is None else temperature,
                    max_tokens=2000
                )
                content = response.choices[0].message.content
                span.set_usage(usage_from_openai(getattr(response, "usage", None)))
                set_span_outputs(span, {"content": content})
                return content

        except Exception as e:
            logger.error(f"生成响应时出错: {e}")
            raise

    async def stream_response(
        self,
        message: str,
        conversation_history: List[Dict[str, str]] = None,
        context: Optional[str] = None
    ) -> AsyncGenerator[str, None]:
        """
        生成流式响应
        """
        try:
            messages = [{"role": "system", "content": self._resolve_system_prompt()}]

            # 添加对话历史
            if conversation_history:
                for msg in conversation_history[-10:]:
                    messages.append({"role": msg["role"], "content": msg["content"]})

            # 如有提供，添加上下文（与 generate_response 共用 global.context_wrap
            # 宿主，T9 双写合并）
            if context:
                messages.append({
                    "role": "user",
                    "content": _build_context_message(context, message),
                })
            else:
                messages.append({"role": "user", "content": message})

            # 流式传输响应（generation 埋点：Langfuse 无 openai autolog，手工包；
            # 用量在 DashScope 终止块里，边透传边捕获）
            with traced_generation(
                "llm.stream_response", model=self.llm_model, inputs=messages
            ) as span:
                stream = await self.client.chat.completions.create(
                    model=self.llm_model,
                    messages=messages,
                    temperature=0.7,
                    max_tokens=2000,
                    stream=True
                )

                stream_usage = None
                parts: List[str] = []
                async for chunk in stream:
                    if getattr(chunk, "usage", None):
                        stream_usage = chunk.usage
                    # DashScope 兼容模式会在流末尾发送 choices 为空的终止块（仅带用量统计），需跳过
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta
                    if delta and delta.content:
                        parts.append(delta.content)
                        yield delta.content
                span.set_usage(usage_from_openai(stream_usage))
                set_span_outputs(span, {"content": "".join(parts)})

        except Exception as e:
            logger.error(f"流式传输响应时出错: {e}")
            raise

    @trace_embedding
    async def generate_embedding(self, text: str) -> List[float]:
        """
        使用配置的嵌入API为文本生成嵌入
        """
        try:
            async with httpx.AsyncClient() as client:
                headers = {
                    "Authorization": f"Bearer {self.embedding_api_key}",
                    "Content-Type": "application/json"
                }

                data = {
                    "model": self.embedding_model,
                    "input": text
                }

                response = await client.post(
                    f"{self.embedding_base_url}/embeddings",
                    headers=headers,
                    json=data,
                    timeout=30.0
                )

                if response.status_code == 200:
                    result = response.json()
                    return result["data"][0]["embedding"]
                else:
                    logger.error(f"嵌入API错误: {response.status_code} - {response.text}")
                    raise Exception(f"嵌入API错误: {response.status_code}")

        except Exception as e:
            logger.error(f"生成嵌入时出错: {e}")
            raise


    async def generate_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 4000,
        temperature: float = 0.2,
        seed: Optional[int] = None,
    ) -> str:
        """通用结构化生成：使用自定义 system prompt，不套用 HR 助手身份。

        seed 固定时兼容 OpenAI 协议的服务（dashscope 等）会尽量确定性采样，
        用于压同输入多次调用的输出漂移；不支持的提供方会忽略该参数。
        """
        kwargs: dict = {}
        if seed is not None:
            kwargs["seed"] = seed
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        with traced_generation(
            "llm.generate_structured", model=self.llm_model, inputs=messages
        ) as span:
            response = await self.client.chat.completions.create(
                model=self.llm_model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                **kwargs,
            )
            content = (response.choices[0].message.content or "").strip()
            span.set_usage(usage_from_openai(getattr(response, "usage", None)))
            set_span_outputs(span, {"content": content})
            return content

    async def generate_suggestions(self, query: str, context: str = "") -> List[str]:
        """
        根据输入生成查询建议
        """
        try:
            # 指令骨架宿主 global.suggestions（T9）；按行解析仍在本调用点
            prompt = _build_suggestions_prompt(query, context)

            with traced_generation(
                "llm.generate_suggestions", model=self.llm_model,
                inputs=[{"role": "user", "content": prompt}],
            ) as span:
                response = await self.client.chat.completions.create(
                    model=self.llm_model,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.7,
                    max_tokens=300
                )
                suggestions_text = response.choices[0].message.content.strip()
                span.set_usage(usage_from_openai(getattr(response, "usage", None)))
                set_span_outputs(span, {"content": suggestions_text})

            # 解析建议
            suggestions = [s.strip() for s in suggestions_text.split("\n") if s.strip()]
            return suggestions[:5]

        except Exception as e:
            logger.error(f"生成建议时出错: {e}")
            raise
