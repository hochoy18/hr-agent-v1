"""LangChain 聊天模型工厂：ChatOpenAI（MLflow 网关或 DashScope 直连，见 settings.chat_endpoint）。

进程内单例；网关与 LLM_API_KEY 均未配置时 chat_llm_available() 返回 False，
调用方（chat 节点）据此回退规则路径，不构造模型实例。
"""
import logging
from typing import Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

_chat_model = None
_router_model = None


def chat_llm_available() -> bool:
    # 网关启用时不依赖 LLM_API_KEY（网关侧配置凭证，客户端 key 仅占位）
    return bool(getattr(settings, "GATEWAY_BASE_URL", None) or getattr(settings, "LLM_API_KEY", None))


def get_chat_model():
    global _chat_model
    if _chat_model is None:
        from langchain_openai import ChatOpenAI

        api_key, base_url, model = settings.chat_endpoint
        _chat_model = ChatOpenAI(
            model=model,
            api_key=api_key,
            base_url=base_url,
            temperature=0.7,
        )
        logger.info("ChatOpenAI 已初始化 model=%s base_url=%s", model, base_url)
    return _chat_model


def get_router_model():
    """路由专用模型：temperature=0、有超时和 token 上限，避免路由循环拖慢主链路。

    注意：网关启用时 AGENT_ROUTER_MODEL 若非空，必须是网关 endpoint 名，而非真实模型名。
    """
    global _router_model
    if _router_model is None:
        from langchain_openai import ChatOpenAI

        api_key, base_url, endpoint_model = settings.chat_endpoint
        model = settings.AGENT_ROUTER_MODEL or endpoint_model
        kwargs = {
            "model": model,
            "api_key": api_key,
            "temperature": 0.0,
            "request_timeout": settings.AGENT_ROUTER_TIMEOUT_SECONDS,
            "max_retries": 0,
            "max_tokens": settings.AGENT_ROUTER_MAX_TOKENS,
            "model_kwargs": {"parallel_tool_calls": False},
            "base_url": base_url,
        }
        _router_model = ChatOpenAI(**kwargs)
        logger.info(
            "Router ChatOpenAI 已初始化 model=%s timeout=%ss max_tokens=%s",
            model,
            settings.AGENT_ROUTER_TIMEOUT_SECONDS,
            settings.AGENT_ROUTER_MAX_TOKENS,
        )
    return _router_model
