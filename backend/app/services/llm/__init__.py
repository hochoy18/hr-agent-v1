"""LLM 传输层包(ADR-0006):chat 族唯一出口 `LLMClient`。

新调用一律 `from app.services.llm import LLMClient`;存量 LLMService.chat 族
方法冻结、动到才迁(收缩面见 tests/llm_call_whitelist.json)。
"""
from app.services.llm.client import (
    Completion,
    LLMClient,
    LLMError,
    LLMRateLimited,
    LLMRefused,
    LLMShapeError,
    LLMSpec,
    LLMTimeout,
    LLMUnavailable,
)

__all__ = [
    "Completion",
    "LLMClient",
    "LLMError",
    "LLMRateLimited",
    "LLMRefused",
    "LLMShapeError",
    "LLMSpec",
    "LLMTimeout",
    "LLMUnavailable",
]
