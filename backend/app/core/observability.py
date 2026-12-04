"""MLflow GenAI 可观测性接入：autolog 初始化 + trace 上下文助手。

接入策略（P0）：
    - `mlflow.langchain.autolog()` 覆盖 LangGraph 主图/子图、节点、create_agent
      ReAct 循环与工具调用（自动出 LLM/TOOL/CHAIN 层级，勿再手工包）；
    - `mlflow.openai.autolog()` 覆盖直连 openai SDK 的调用
      （LLMService 对话/流式/结构化生成、CompatibleOpenAIEmbeddings 的 embeddings.create）；
    - 裸 httpx 的 LLMService.generate_embedding autolog 抓不到，用 `trace_embedding` 手工包 EMBEDDING span；
    - `set_trace_context` 在图执行中把 conversation_id/user 绑到当前 trace，UI 按会话聚合。

接入策略（P1，Dify + RAG）：
    - autolog 同样抓不到 DifyService 的裸 httpx 与 RAG 的 SQLAlchemy 检索 / DashScope 重排，
      统一用 `traced_span` 手工补 span：Dify 工作流（trace_dify_sync/stream 装饰器）、
      rag.ask_question 根 span（把分类/改写/检索/生成聚进一条 trace）、
      rag.retrieve.vector / rag.retrieve.keyword RETRIEVER、rag.rerank RERANKER、
      document.semantic_search RETRIEVER；
    - traced_span 在无活跃 trace 的入口（如 /hr-workflows 端点）会自动成一条新 trace 的根，
      在 LangGraph 节点内则作为子 span 嵌进现有 trace，调用点无需区分。

安全边界：MLFLOW_ENABLED=False 或 tracking server 不可达时全部退化为 no-op，
初始化失败只告警不抛出，绝不阻断业务启动与请求。
"""
from __future__ import annotations

import functools
import json
import logging
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

_initialized = False
_enabled = False


def is_enabled() -> bool:
    """MLflow 是否已成功初始化（初始化之前/失败均为 False）。"""
    return _enabled


def init_observability() -> bool:
    """应用启动时调用一次：连接 tracking server 并开启 autolog。幂等。"""
    global _initialized, _enabled
    if _initialized:
        return _enabled
    _initialized = True

    if not settings.MLFLOW_ENABLED:
        logger.info("MLFLOW_ENABLED=False，跳过 MLflow 可观测性初始化")
        return False

    try:
        import mlflow

        mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
        # 按名称 get-or-create；与本地已建的 hr-ai 实验直接对上
        experiment = mlflow.set_experiment(experiment_name=settings.MLFLOW_EXPERIMENT_NAME)
        mlflow.langchain.autolog()  # LangChain + LangGraph 全链路
        mlflow.openai.autolog()  # openai SDK 直连（含 embeddings.create）
        _enabled = True
        logger.info(
            "MLflow 可观测性已开启 uri=%s experiment=%s(id=%s)",
            settings.MLFLOW_TRACKING_URI,
            settings.MLFLOW_EXPERIMENT_NAME,
            experiment.experiment_id,
        )
    except Exception as exc:
        _enabled = False
        logger.warning(
            "MLflow 初始化失败，可观测性降级为 no-op（不影响业务）: %s: %s",
            type(exc).__name__,
            exc,
        )
    return _enabled


def set_trace_context(
    *,
    session_id: Optional[str] = None,
    user: Optional[str] = None,
    tags: Optional[Dict[str, Any]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """把会话/用户/业务标签绑到当前活跃 trace；未启用或无活跃 trace 时静默 no-op。

    只在 autolog 已建好 trace 的位置调用（如 LangGraph 节点内部），
    不要在请求入口裸调——那时还没有活跃 span。
    """
    if not _enabled:
        return
    try:
        import mlflow

        kwargs: Dict[str, Any] = {}
        if session_id:
            kwargs["session_id"] = str(session_id)
        if user:
            kwargs["user"] = str(user)
        if tags:
            kwargs["tags"] = {k: v for k, v in tags.items() if v is not None}
        if metadata:
            kwargs["metadata"] = metadata
        if not kwargs:
            return
        mlflow.update_current_trace(**kwargs)
    except Exception as exc:
        logger.debug("MLflow set_trace_context 失败（忽略）: %s", exc)


def trace_embedding(fn):
    """手工 EMBEDDING span：包 LLMService.generate_embedding（裸 httpx，autolog 抓不到）。

    输入记原文与模型名；输出向量本体对 UI 无意义，只记维度与前 8 维预览。
    """

    @functools.wraps(fn)
    async def wrapper(self, text: str, *args, **kwargs):
        if not _enabled:
            return await fn(self, text, *args, **kwargs)
        try:
            import mlflow
            from mlflow.entities import SpanType
        except Exception:
            return await fn(self, text, *args, **kwargs)

        with mlflow.start_span(name="generate_embedding", span_type=SpanType.EMBEDDING) as span:
            span.set_inputs({"text": text, "model": getattr(self, "embedding_model", None)})
            vector = await fn(self, text, *args, **kwargs)
            values = vector or []
            span.set_outputs(
                {
                    "model": getattr(self, "embedding_model", None),
                    "dimensions": len(values),
                    "preview": values[:8],
                }
            )
            return vector

    return wrapper


# ---------------------------------------------------------------------------
# P1：通用手工 span + Dify 工作流埋点
# ---------------------------------------------------------------------------

# 写入 span 的单个字符串截断上限（简历原文、检索正文等长文本进 trace 会很大，UI 也读不动）
_MAX_TEXT = 2000


class _NoopSpan:
    """未启用/启动失败时的占位对象，方法签名对齐 LiveSpan，全部静默 no-op。"""

    def set_inputs(self, inputs: Any) -> None:
        pass

    def set_outputs(self, outputs: Any) -> None:
        pass

    def set_attribute(self, key: str, value: Any) -> None:
        pass

    def set_attributes(self, attributes: Dict[str, Any]) -> None:
        pass

    def set_description(self, description: str) -> None:
        pass


_NOOP_SPAN = _NoopSpan()


def _clip(value: Any) -> Any:
    """递归截断超长字符串，保持 span inputs/outputs 可读且体积可控。"""
    if isinstance(value, str):
        if len(value) <= _MAX_TEXT:
            return value
        return value[:_MAX_TEXT] + f"...[truncated {len(value) - _MAX_TEXT} chars]"
    if isinstance(value, dict):
        return {k: _clip(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clip(v) for v in value]
    return value


def _span_type(name: str) -> Any:
    """把 'RETRIEVER' 等字符串解析成 SpanType 成员；不认识的退化为 CHAIN。"""
    try:
        from mlflow.entities import SpanType

        return getattr(SpanType, str(name).upper(), SpanType.CHAIN)
    except Exception:
        return name


@contextmanager
def traced_span(
    name: str,
    span_type: str = "CHAIN",
    inputs: Optional[Any] = None,
    *,
    session_id: Optional[str] = None,
    user: Optional[str] = None,
    tags: Optional[Dict[str, Any]] = None,
) -> Iterator[Any]:
    """通用手工 span（autolog 抓不到的裸 httpx / SQLAlchemy / DashScope 调用）。

    - 图外入口（如 /hr-workflows 端点）无活跃 trace 时，自动成为新 trace 的根 span；
      图内（LangGraph 节点里）则作为子 span 嵌进当前 trace，调用点无需区分；
    - 未启用时 yield _NoopSpan，业务路径零开销、零异常；
    - with 体内抛出的异常由 start_span 的上下文管理自动记为 ERROR 并向上传播，勿吞。

    用法::

        with traced_span("rag.retrieve.vector", "RETRIEVER", inputs={...}) as span:
            result = do_search()
            set_span_outputs(span, {"count": len(result)})
    """
    if not _enabled:
        yield _NOOP_SPAN
        return
    try:
        import mlflow

        cm = mlflow.start_span(name=name, span_type=_span_type(span_type))
    except Exception as exc:
        logger.debug("MLflow start_span 失败（降级忽略）: %s", exc)
        yield _NOOP_SPAN
        return
    with cm as span:
        if inputs is not None:
            try:
                span.set_inputs(_clip(inputs))
            except Exception:
                pass
        if session_id or user or tags:
            set_trace_context(session_id=session_id, user=user, tags=tags)
        yield span


def set_span_outputs(span: Any, outputs: Any) -> None:
    """带截断与容错的 set_outputs。"""
    try:
        span.set_outputs(_clip(outputs))
    except Exception:
        pass


def set_span_attributes(span: Any, attributes: Dict[str, Any]) -> None:
    """批量 set_attribute，容错；值为 None 的键会被跳过。"""
    try:
        clean = {k: v for k, v in attributes.items() if v is not None}
        if clean:
            span.set_attributes(clean)
    except Exception:
        pass


def _set_dify_token_usage(span: Any, usage: Optional[Dict[str, Any]]) -> None:
    """把 Dify usage 写成 mlflow.chat.tokenUsage 属性，与 autolog 的 LLM span 展示口径一致。"""
    if not usage:
        return
    try:
        mapped = {
            "input_tokens": usage.get("prompt_tokens"),
            "output_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
        }
        clean = {k: v for k, v in mapped.items() if v is not None}
        if clean:
            span.set_attribute("mlflow.chat.tokenUsage", json.dumps(clean))
    except Exception:
        pass


def trace_dify_sync(fn):
    """DifyService.call_workflow_sync 装饰器：裸 httpx 的 blocking 调用补 WORKFLOW span。

    输入记 workflow_type/query/additional_inputs（长文本自动截断）；
    输出从 blocking 响应里提取 answer/metadata.usage/message_id；
    conversation_id 优先用入参，入参为空时回填响应返回的会话 ID（图形外入口靠它聚合）。
    """

    @functools.wraps(fn)
    async def wrapper(
        self,
        workflow_type: int,
        query: str,
        conversation_id: Optional[str] = None,
        additional_inputs: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ):
        if not _enabled:
            return await fn(self, workflow_type, query, conversation_id, additional_inputs, **kwargs)

        inputs = {
            "workflow_type": workflow_type,
            "query": query,
            "additional_inputs": additional_inputs,
        }
        with traced_span(
            f"dify.workflow.{workflow_type}",
            "WORKFLOW",
            inputs=inputs,
            session_id=conversation_id,
            tags={"dify.mode": "blocking"},
        ) as span:
            resp = await fn(self, workflow_type, query, conversation_id, additional_inputs, **kwargs)

            answer = usage = message_id = None
            conv = conversation_id
            if isinstance(resp, dict):
                answer = resp.get("answer")
                metadata = resp.get("metadata") or {}
                usage = metadata.get("usage")
                conv = resp.get("conversation_id") or conv
                message_id = resp.get("message_id")
            set_span_outputs(
                span,
                {
                    "answer": answer,
                    "usage": usage,
                    "message_id": message_id,
                    "conversation_id": conv,
                },
            )
            _set_dify_token_usage(span, usage)
            if conv and not conversation_id:
                set_trace_context(session_id=conv)
            return resp

    return wrapper


def trace_dify_stream(fn):
    """DifyService.call_workflow_stream 装饰器：SSE 透传的同时旁路聚合，收尾写进 span。

    从透传的 chunk 里解析：message 事件累计 answer 增量、message_end 取 usage/conversation_id、
    workflow_finished 取终态与 total_tokens、error 事件记错误信息。只做解析，不改透传内容。
    """

    @functools.wraps(fn)
    async def wrapper(
        self,
        workflow_type: int,
        query: str,
        conversation_id: Optional[str] = None,
        additional_inputs: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ):
        if not _enabled:
            async for chunk in fn(self, workflow_type, query, conversation_id, additional_inputs, **kwargs):
                yield chunk
            return

        inputs = {
            "workflow_type": workflow_type,
            "query": query,
            "additional_inputs": additional_inputs,
        }
        answer_parts: list = []
        usage: Optional[Dict[str, Any]] = None
        message_id = None
        conv = conversation_id
        error = None
        events = 0

        with traced_span(
            f"dify.workflow.{workflow_type}",
            "WORKFLOW",
            inputs=inputs,
            session_id=conversation_id,
            tags={"dify.mode": "streaming"},
        ) as span:
            async for chunk in fn(self, workflow_type, query, conversation_id, additional_inputs, **kwargs):
                events += 1
                try:
                    data = json.loads(chunk)
                except (json.JSONDecodeError, TypeError, ValueError):
                    data = None
                if isinstance(data, dict):
                    event = str(data.get("event") or "").lower()
                    if event == "message" and data.get("answer"):
                        answer_parts.append(str(data["answer"]))
                    elif event == "message_end":
                        metadata = data.get("metadata") or {}
                        usage = metadata.get("usage") or usage
                        conv = data.get("conversation_id") or conv
                        message_id = data.get("message_id") or message_id
                    elif event == "workflow_finished":
                        wf_data = data.get("data") or {}
                        if wf_data.get("total_tokens") and not usage:
                            usage = {"total_tokens": wf_data["total_tokens"]}
                        status = wf_data.get("status")
                        if status and status not in ("succeeded", "finished"):
                            error = wf_data.get("error") or status
                        conv = data.get("conversation_id") or conv
                    elif event == "error":
                        error = data.get("message") or "dify_stream_error"
                yield chunk

            set_span_outputs(
                span,
                {
                    "answer": "".join(answer_parts),
                    "usage": usage,
                    "message_id": message_id,
                    "conversation_id": conv,
                    "sse_events": events,
                    "error": error,
                },
            )
            _set_dify_token_usage(span, usage)
            if conv and not conversation_id:
                set_trace_context(session_id=conv)

    return wrapper
