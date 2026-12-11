"""Langfuse 可观测性接入:观测门面 + 脱敏 + 会话绑定(Issue #18,ADR 0004)。

接入策略(对齐 docs/plan-langfuse-migration.md §1/§3 PR-1):
    - 对外签名冻结(is_enabled / init_observability / set_trace_context / traced_span /
      set_span_outputs / set_span_attributes / trace_embedding / trace_dify_sync /
      trace_dify_stream),业务代码除接线点外零改动;
    - Langfuse 无进程级 autolog:LangChain/LangGraph 调用点显式挂
      `CallbackHandler`(统一由 `tracing_config()` 产出 callbacks+metadata),
      裸 openai SDK 出口用 `traced_generation` 手工补 generation;
    - 裸 httpx 的 embedding / Dify 工作流仍由本门面手工包 span,
      类型映射:RETRIEVER→retriever、RERANKER→retriever+metadata 区分
      (SDK 无独立 reranker 类型)、EMBEDDING→embedding、LLM 出口→generation、
      WORKFLOW/CHAIN→span;
    - session/user/tags 绑定:入口 `tracing_config` 建 handler 并登记为"根"
      (contextvar,同会话嵌套复用同一实例 → 单 trace);图内节点中途用
      `set_trace_context`:主通道是**标记 span**(公开 API,propagate 上下文
      里开 trace.context 短 span 挂进 trace,v4 按 observations 聚合 trace 级
      tags/metadata),失败才回退**根 span 私有直写**(趁链根 recording 写
      langfuse.trace.*);异步 LangGraph 回调跑在 langchain 拷贝的 context 里,
      裸 propagate attach 触达不了回调后续 observation(SDK 源码自证);
    - 手工 span(traced_span/traced_generation)在 ambient 无效时自动补
      trace_context,并在 binding 的 propagate 上下文内创建(session/user 走
      公开通道落进行属性,直写仅兜底),保证挂进本请求 trace 并进 session 视图。

脱敏:client 构造挂 `mask_otel_spans` 钩子(导出前拦截,手机/身份证/邮箱打码;
metadata 属性为 JSON 编码,loads→递归打码→dumps 往返)。钩子一旦抛异常,
Langfuse 会**静默丢弃整批导出**,故钩子必须 fail-open:任何异常返回 None(不改)。
`_MAX_TEXT=2000` 截断纪律原样保留。

安全边界:LANGFUSE_ENABLED=False 或平台失联时门面全部退化为 no-op,初始化失败
只告警不抛出,绝不阻断业务启动与请求。

过渡期(至 PR-3):MLflow autolog 由 MLFLOW_ENABLED 独立开关保留双写,registry
面仍在 MLflow(#19 换轨);门面手工 span 不再进 MLflow,以 Langfuse 为权威。
"""
from __future__ import annotations

import contextvars
import functools
import json
import logging
import re
import sys
from contextlib import contextmanager, ExitStack
from typing import Any, Dict, Iterator, List, Optional, Union

from app.core.config import settings

logger = logging.getLogger(__name__)

_initialized = False
_enabled = False
_client: Any = None


def is_enabled() -> bool:
    """Langfuse 门面是否已成功初始化(初始化之前/失败均为 False)。"""
    return _enabled


def get_client() -> Any:
    """已初始化的 Langfuse client;未启用时为 None(冒烟脚本读回用)。"""
    return _client if _enabled else None


def init_observability() -> bool:
    """应用启动时调用一次:初始化 Langfuse 门面;MLflow autolog 过渡期独立保留。幂等。"""
    global _initialized, _enabled, _client
    if _initialized:
        return _enabled
    _initialized = True

    # 过渡双写:MLflow autolog(langchain/openai)只受 MLFLOW_ENABLED 支配,PR-3 拆
    if settings.MLFLOW_ENABLED:
        _init_mlflow_autolog()

    if not settings.LANGFUSE_ENABLED:
        logger.info("LANGFUSE_ENABLED=False,观测门面退化为 no-op")
        return False

    try:
        from langfuse import Langfuse

        kwargs: Dict[str, Any] = {
            "environment": settings.LANGFUSE_ENVIRONMENT or "development",
            "mask_otel_spans": _mask_otel_spans,
        }
        if settings.LANGFUSE_PUBLIC_KEY:
            kwargs["public_key"] = settings.LANGFUSE_PUBLIC_KEY
        if settings.LANGFUSE_SECRET_KEY:
            kwargs["secret_key"] = settings.LANGFUSE_SECRET_KEY
        if settings.LANGFUSE_BASE_URL:
            kwargs["base_url"] = settings.LANGFUSE_BASE_URL
        client = Langfuse(**kwargs)
        if not client.auth_check():
            logger.warning("Langfuse auth_check 失败,可观测性降级为 no-op(不影响业务)")
            return False
        _client = client
        _enabled = True
        logger.info(
            "Langfuse 可观测性已开启 base_url=%s environment=%s",
            settings.LANGFUSE_BASE_URL, settings.LANGFUSE_ENVIRONMENT,
        )
    except Exception as exc:
        _enabled = False
        logger.warning(
            "Langfuse 初始化失败,可观测性降级为 no-op(不影响业务): %s: %s",
            type(exc).__name__, exc,
        )
    return _enabled


def _init_mlflow_autolog() -> None:
    """过渡期 MLflow autolog 双写(签名行为与 PR-1 之前一致);失败只告警。"""
    try:
        import mlflow

        mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
        experiment = mlflow.set_experiment(experiment_name=settings.MLFLOW_EXPERIMENT_NAME)
        mlflow.langchain.autolog()
        mlflow.openai.autolog()
        logger.info(
            "MLflow autolog 过渡双写已开启 uri=%s experiment=%s(id=%s)",
            settings.MLFLOW_TRACKING_URI,
            settings.MLFLOW_EXPERIMENT_NAME,
            experiment.experiment_id,
        )
    except Exception as exc:
        logger.warning(
            "MLflow autolog 初始化失败(过渡双写跳过,不影响业务): %s: %s",
            type(exc).__name__, exc,
        )


# ---------------------------------------------------------------------------
# 标签形态:业务侧传 dict/iterable,Langfuse tags 为扁平 list[str]
# ---------------------------------------------------------------------------

def _tags_to_list(tags: Optional[Union[Dict[str, Any], list, tuple, set]]) -> List[str]:
    """dict {"route.intent": "chat"} → ["route.intent=chat"];可迭代原样转 str。

    None 值键跳过(与原 MLflow 行为一致)。
    """
    if not tags:
        return []
    if isinstance(tags, dict):
        return [f"{k}={v}" for k, v in tags.items() if v is not None]
    return [str(t) for t in tags if t is not None]


# ---------------------------------------------------------------------------
# 会话绑定与 LangChain 接线
# ---------------------------------------------------------------------------

# 请求级"根 handler"注册表:async LangGraph 节点回调跑在 langchain 拷贝的
# context 里(SDK CallbackHandler 源码注释自证),裸 propagate attach 触达不了
# 回调后续 observation。注册表提供 handler.last_trace_id(公开属性)给
# _publish_trace_attrs(标记 span 主通道)与 _ambient_trace_binding;链根 span
# 直写(langfuse.trace.* on recording span)只作标记 span 失败时的兜底。
# contextvar 的 task 拷贝语义天然按请求隔离;按 session 判重防嵌套覆盖。
_root_handler_var: "contextvars.ContextVar[Optional[tuple]]" = contextvars.ContextVar(
    "hr_agent_langfuse_root_handler", default=None
)

# prompt 原生链接的接力位(#19):loader 在 generation 之外解析时先落这里,
# 下一个 traced_generation 创建 generation 时 consume-once(SDK 后端只给
# generation 类 observation 建 prompt 链接,即时落属性对普通 span 无效)。
_PENDING_PROMPT_LINK: "contextvars.ContextVar[Optional[Dict[str, Any]]]" = contextvars.ContextVar(
    "hr_agent_langfuse_pending_prompt_link", default=None
)


def _register_root_handler(
    handler: Any, session_id: Optional[str], user: Optional[str]
) -> None:
    """登记本 context 首个(=最外层)handler;更外层的永不被内层覆盖。

    覆盖条件:未登记 → 登记;已登记但换了 session(同请求嵌套 session 相同,
    外层保持;同 task 串跑新请求 session 不同 → 以更外为准覆盖)。
    """
    try:
        cur = _root_handler_var.get()
        if cur is None or (session_id is not None and cur[1] != session_id):
            _root_handler_var.set((handler, session_id, user))
    except Exception:  # contextvar 操作理论上不会抛,防御
        pass


def _root_recording_span() -> Optional[Any]:
    """取根 handler 链根 observation 仍 recording 的 OTel span;取不到返回 None。

    async LangGraph 里 propagate 触达不了回调创建的 observation(拷贝 context),
    趁链根 span 未 end 时直写属性是唯一的可靠通道;fail-open。
    """
    try:
        entry = _root_handler_var.get()
        if entry is None:
            return None
        handler = entry[0]
        # [SDK 5.3.0 私有耦合] 本函数与 _stamp_root_trace_attrs 读三处非公开契约:
        # handler._runs、observation._otel_span、otel_span._attributes。全部只在
        # 公开通道(marker span/propagate)够不着时兜底触私,任一路径失败都
        # fail-open 回公开面(test_observability_langfuse 覆盖),不会炸业务;
        # **升级 Langfuse SDK 必须复核这三处形状**。
        runs = getattr(handler, "_runs", None)
        if not runs:
            return None
        root_obs = next(iter(runs.values()), None)  # 首个登记 = 链根
        otel_span = getattr(root_obs, "_otel_span", None)
        if otel_span is None or not otel_span.is_recording():
            return None
        return otel_span
    except Exception:
        return None


def _stamp_root_trace_attrs(
    *,
    tags: List[str],
    session_id: Optional[str],
    user: Optional[str],
) -> None:
    """把 tags/session/user 合并写进根 handler 链根 observation 的 OTel 属性。

    只动仍 recording 的 span(链结束前都成立);任何异常静默吞掉(fail-open)。
    """
    try:
        if not tags and not session_id and not user:
            return
        otel_span = _root_recording_span()
        if otel_span is None:
            return
        from langfuse._client.attributes import LangfuseOtelSpanAttributes

        if tags:
            # _attributes = [私有耦合③],升级须复核(见 _root_recording_span 注记)
            raw = getattr(otel_span, "_attributes", {}).get(
                LangfuseOtelSpanAttributes.TRACE_TAGS
            ) or []
            # SDK 双通路:OTel context 路存 list,baggage 路存 JSON 字符串
            # (propagation.py:547);字符串直接 list() 会拆成单字符污染标签。
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    raw = []
            if not isinstance(raw, list):
                raw = []
            existing = [str(t) for t in raw]
            merged = existing + [t for t in tags if t not in existing]
            otel_span.set_attribute(LangfuseOtelSpanAttributes.TRACE_TAGS, merged)
        if session_id:
            otel_span.set_attribute(
                LangfuseOtelSpanAttributes.TRACE_SESSION_ID, str(session_id)
            )
        if user:
            otel_span.set_attribute(
                LangfuseOtelSpanAttributes.TRACE_USER_ID, str(user)
            )
    except Exception as exc:
        logger.debug("Langfuse 根 span 补写 trace 属性失败(忽略): %s", exc)


def _root_observation_id() -> Optional[str]:
    """链根 observation 的 id(=trace 上第一行)。trace_context 若不传
    parent_span_id,SDK 会合成**随机** span_id 当父(client.py:1855
    _create_remote_parent_span),导出的 parentObservationId 永远悬空 ——
    显式传链根 id 才能干净嵌进 trace。fail-open。"""
    try:
        entry = _root_handler_var.get()
        if entry is None:
            return None
        runs = getattr(entry[0], "_runs", None)
        if not runs:
            return None
        root_obs = next(iter(runs.values()), None)
        oid = getattr(root_obs, "id", None)
        return str(oid) if oid else None
    except Exception:
        return None


def _ambient_trace_binding() -> Optional[Dict[str, Optional[str]]]:
    """异步图节点里 ambient context 无 langfuse span 时,给出本请求根 trace 的
    绑定 {"trace_id", "parent_observation_id", "session_id", "user"},让手工
    observation 挂进当前请求 trace 并自带 session/user 行属性(Langfuse v4 按
    observation 行上的 session.id 聚合,仅挂 trace_id 不进 session 视图)。

    条件:本 context 登记过根 handler(tracing_config 自动登记)且其链根已分配
    trace_id;ambient OTel span 无效(有效则正常嵌套,无需干预)。fail-open。
    """
    try:
        from opentelemetry import trace as otel_trace

        if otel_trace.get_current_span().get_span_context().is_valid:
            return None
        entry = _root_handler_var.get()
        if entry is None:
            return None
        tid = getattr(entry[0], "last_trace_id", None)
        if not tid:
            return None
        return {
            "trace_id": str(tid),
            "parent_observation_id": _root_observation_id(),
            "session_id": entry[1],
            "user": entry[2],
        }
    except Exception:
        return None


def _binding_trace_context(
    binding: Optional[Dict[str, Optional[str]]]
) -> Optional[Dict[str, str]]:
    """binding → start_as_current_observation 的 trace_context。

    parent_span_id 必须显式给(取链根 observation id):SDK 缺省时用**随机**
    span_id 合成 remote parent(client.py:1855),导出的 parentObservationId
    永远指向不存在的行(悬挂父链)。
    """
    if not binding or not binding.get("trace_id"):
        return None
    tc: Dict[str, str] = {"trace_id": str(binding["trace_id"])}
    parent = binding.get("parent_observation_id")
    if parent:
        tc["parent_span_id"] = str(parent)
    return tc


def _stamp_obs_binding(obs: Any, binding: Optional[Dict[str, Optional[str]]]) -> None:
    """把 binding 里的 session/user 写进 observation 的 OTel 属性。"""
    if not binding:
        return
    try:
        from langfuse._client.attributes import LangfuseOtelSpanAttributes

        otel_span = getattr(obs, "_otel_span", None)
        if otel_span is None or not otel_span.is_recording():
            return
        if binding.get("session_id"):
            otel_span.set_attribute(
                LangfuseOtelSpanAttributes.TRACE_SESSION_ID, binding["session_id"]
            )
        if binding.get("user"):
            otel_span.set_attribute(
                LangfuseOtelSpanAttributes.TRACE_USER_ID, binding["user"]
            )
    except Exception as exc:
        logger.debug("Langfuse observation 绑定补写失败(忽略): %s", exc)


@contextmanager
def _binding_propagate_cm(binding: Optional[Dict[str, Optional[str]]]):
    """把 binding 的 session/user 用 propagate_attributes 罩进当前 context,
    让随后 start_as_current_observation 创建的 observation 在 on_start 时
    自带 session.id/user.id 行属性 —— 公开 API,Langfuse v4 按行聚合 session
    视图的必要条件。无 binding 或 SDK 异常时退化为空上下文(直写兜底仍在调用方)。
    """
    pc = None
    if binding and (binding.get("session_id") or binding.get("user")):
        try:
            from langfuse import propagate_attributes

            pc = propagate_attributes(
                session_id=str(binding["session_id"]) if binding.get("session_id") else None,
                user_id=str(binding["user"]) if binding.get("user") else None,
            )
            pc.__enter__()
        except Exception:
            pc = None
    try:
        yield pc
    finally:
        if pc is not None:
            try:
                pc.__exit__(None, None, None)
            except Exception:
                pass


def _publish_trace_attrs(
    *,
    tags: List[str],
    session_id: Optional[str],
    user: Optional[str],
    metadata: Optional[Dict[str, Any]],
) -> bool:
    """公开 API 主通道:在 propagate_attributes 上下文里开一个短标记 span
    (name=trace.context),挂到本请求 trace。

    原理:span_processor.on_start 会把 propagated context 合并进新建
    observation(session.id/user.id/langfuse.trace.tags/trace.metadata.*),
    而 Langfuse v4 的 trace 级 tags/metadata 按 observations 聚合 → 等价于
    给 trace 补属性,全程只用 langfuse 公开接口。失败返回 False,调用方
    回退根 span 私有直写。
    """
    try:
        entry = _root_handler_var.get()
        if entry is None:
            return False
        tid = getattr(entry[0], "last_trace_id", None)
        if not tid:
            return False
        # 兜底用登记 entry 的 session/user:tags-only 调用(如路由中途补标)若
        # 不带 session,marker 行 session 为空,session 维度的读回(metrics/
        # get_many by session)会漏掉它——trace 级聚合虽有 tags,门禁不可见。
        sess = session_id or entry[1]
        usr = user or entry[2]
        from langfuse import propagate_attributes

        with propagate_attributes(
            session_id=str(sess) if sess else None,
            user_id=str(usr) if usr else None,
            tags=tags or None,
            metadata=metadata,
        ):
            tc: Dict[str, str] = {"trace_id": str(tid)}
            pid = _root_observation_id()
            if pid:
                tc["parent_span_id"] = pid
            with _client.start_as_current_observation(
                name="trace.context",
                as_type="span",
                trace_context=tc,
            ):
                pass
        return True
    except Exception as exc:
        logger.debug("Langfuse 标记 span 发布 trace 属性失败(回退直写): %s", exc)
        return False


def set_trace_context(
    *,
    session_id: Optional[str] = None,
    user: Optional[str] = None,
    tags: Optional[Dict[str, Any]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """把会话/用户/业务标签绑到当前活跃 trace;未启用时静默 no-op。

    三通道,按优先级:
    1) **标记 span**(主,公开 API):propagate_attributes 上下文里开一个
       trace.context 短 span 挂进本请求 trace,v4 按 observations 聚合
       trace 级 tags/metadata → 属性落到 trace 上。
    2) **根 span 直写**(备,私有属性):标记 span 失败(无 trace id /
       SDK 异常)时,趁链根 span 仍 recording 直写 langfuse.trace.*。
    3) `propagate_attributes` enter 不 detach(补,同 context 后续子 span
       继续继承;同步链上尤其有用)。

    入口绑定优先用 tracing_config(写进链根 metadata);本函数供图内节点
    (路由决策后才产生的 intent 等)中途补绑。
    """
    if not _enabled:
        return
    try:
        tag_list = _tags_to_list(tags)
        md = None
        if metadata:
            md = {k: v for k, v in metadata.items() if v is not None} or None
        if not (session_id or user or tag_list or md):
            return
        published = _publish_trace_attrs(
            tags=tag_list, session_id=session_id, user=user, metadata=md
        )
        if not published:
            _stamp_root_trace_attrs(
                tags=tag_list, session_id=session_id, user=user
            )
        from langfuse import propagate_attributes

        pc = propagate_attributes(
            session_id=str(session_id) if session_id else None,
            user_id=str(user) if user else None,
            tags=tag_list or None,
            metadata=md,
        )
        pc.__enter__()
    except Exception as exc:
        logger.debug("Langfuse set_trace_context 失败(忽略): %s", exc)


def tracing_config(
    *,
    session_id: Optional[str] = None,
    user: Optional[str] = None,
    tags: Optional[Dict[str, Any]] = None,
    trace_name: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """LangChain/LangGraph 调用统一配置助手:产出 callbacks + metadata。

    用法::

        config = {**config, **tracing_config(session_id=cid, user=uid,
                                              tags={"route.source": "agent"},
                                              trace_name="chat-response")}
        await graph.ainvoke(inputs, config)

    - CallbackHandler 识别的 metadata 键:langfuse_session_id / langfuse_user_id /
      langfuse_tags / langfuse_trace_name / langfuse_prompt(SDK 5.3.0 实测);
    - 未启用/构造失败返回 {}(merge 后等价于裸 config,零影响);
    - 同会话嵌套调用**复用**入口登记的 handler 实例(best-practices:一次请求
      一个 handler,run 状态按 run_id 组织在实例内)。注意:被独立 ainvoke 的
      子链在 SDK 眼里 parent_run_id=None,必开新 trace(agent.router 式平行
      trace 不因复用合并)——同一请求的多条 trace 靠相同 session/user/tags 在
      session 视图聚合。换会话/未登记时新建并登记。
    """
    if not _enabled:
        return {}
    try:
        from langfuse.langchain import CallbackHandler

        md: Dict[str, Any] = dict(metadata or {})
        if session_id:
            md["langfuse_session_id"] = str(session_id)
        if user:
            md["langfuse_user_id"] = str(user)
        if tags:
            tag_list = _tags_to_list(tags)
            if tag_list:
                md["langfuse_tags"] = tag_list
        if trace_name:
            md["langfuse_trace_name"] = trace_name
        sess_str = str(session_id) if session_id else None
        handler: Any = None
        entry = _root_handler_var.get()
        if entry is not None and (sess_str is None or entry[1] == sess_str):
            handler = entry[0]  # 嵌套复用 → 单 trace
        if handler is None:
            handler = CallbackHandler()
            _register_root_handler(
                handler, sess_str, str(user) if user else None
            )
        return {"callbacks": [handler], "metadata": md}
    except Exception as exc:
        logger.debug("Langfuse tracing_config 构造失败(降级为裸 config): %s", exc)
        return {}


def _apply_prompt_attrs(otel_span: Any, *, name: str, version: Any, source: str) -> None:
    try:
        otel_span.set_attribute(
            "langfuse.observation.metadata.prompt.name", json.dumps(name)
        )
        otel_span.set_attribute(
            "langfuse.observation.metadata.prompt.version", json.dumps(version)
        )
        otel_span.set_attribute(
            "langfuse.observation.metadata.prompt.source", json.dumps(source)
        )
    except Exception as exc:
        logger.debug("Langfuse prompt 属性写入失败(忽略): %s", exc)


def record_prompt_source(*, name: str, version: Any, source: str) -> None:
    """过渡件(§3 PR-1):把 prompt 解析结果记进当前 observation metadata。

    registry 换轨(#19)前后 trace 都带 prompt.name/version/source,可追溯不断档。
    优先写当前活跃 span;async 图节点里 prompt 多在 generation 打开前解析
    (ambient 无 span),此时回退写进本请求链根 observation —— 即 trace 根,
    满足"trace metadata 记 prompt 三件套"。两者皆无(脚本预热期)静默跳过。
    """
    if not _enabled:
        return
    try:
        from opentelemetry import trace as otel_trace

        span = otel_trace.get_current_span()
        if (
            span is not None
            and span.get_span_context().is_valid
            and span.is_recording()
        ):
            _apply_prompt_attrs(span, name=name, version=version, source=source)
            return
        root = _root_recording_span()
        if root is not None:
            _apply_prompt_attrs(root, name=name, version=version, source=source)
    except Exception as exc:
        logger.debug("Langfuse record_prompt_source 失败(忽略): %s", exc)


def _consume_pending_prompt_link() -> Optional[Dict[str, Any]]:
    """取走并清空待接力的 prompt 链接(一次性,消费方=traced_generation)。"""
    pending = _PENDING_PROMPT_LINK.get()
    if pending is not None:
        _PENDING_PROMPT_LINK.set(None)
    return pending


class _PromptLink:
    """创建轨的 PromptClient 鸭型(SDK 5.3.0 实测,live 门 4 教训 2026-12-11)。

    ``start_as_current_observation(prompt=…)`` 的类型标注是 ``Optional[PromptClient]``,
    建属性时纯 getattr 读 ``.name/.version/.is_fallback``(attributes.py:139,无
    isinstance 闸)——**裸 dict 直接 AttributeError**。即时轨
    (``propagate_attributes``)官方吃 Mapping 所以 dict 无恙,两轨判据不同。
    """

    __slots__ = ("name", "version", "is_fallback")

    def __init__(self, name: str, version: int) -> None:
        self.name = name
        self.version = version
        self.is_fallback = False


def _prompt_for_create(link: Any) -> Any:
    """内部 dict 载荷 → 创建轨可吃的对象;已是真 PromptClient 则原样透传。

    坏值按 SDK propagation ``_extract_propagated_prompt`` 同款口径丢弃:数字串
    version 先转 int;name 非空 str 不满足、version 非 int(bool 也不算)→ 返回
    None 弃链。宁可少一条链接(三件套 metadata 仍在),也不让观测性代码炸掉
    generation 创建——与"链接是附加信息"纪律一致。
    """
    if link is None:
        return None
    if hasattr(link, "is_fallback"):  # 真 PromptClient(含 is_fallback=True 场景,SDK 自行跳链)
        return link
    if not isinstance(link, dict):
        logger.debug("prompt 链接载荷类型不支持(弃链): %r", link)
        return None
    name = link.get("name")
    version = link.get("version")
    if isinstance(version, str) and version.isdigit():
        version = int(version)
    if not isinstance(name, str) or not name or not isinstance(version, int) or isinstance(version, bool):
        logger.debug("prompt 链接字段非法(弃链): %r", link)
        return None
    return _PromptLink(name, version)


def link_prompt_to_trace(name: str, version: Any) -> None:
    """原生 prompt↔trace 链接(Issue #19,取代 MLflow linkedPrompts 内部 API hack)。

    SDK 事实(5.3.0,``propagate_attributes`` docstring 原文):后端**只对
    generation 类 observation 建链接**;"先解析、后开 generation"是业务链的
    常态形状(load_prompt 在 ``traced_generation`` 之外被调),单靠即时落属性
    链接永远落空。故双轨:

    - **接力轨(生产主路径)**:把 ``{"name","version"}`` 存入 contextvar,
      由下一个 ``traced_generation`` 创建 generation 时经 SDK 一等公民
      ``prompt=`` 参数消费(consume-once,后写覆盖先写——每个 observation 平台
      只挂一个 prompt 链接,完整账本看 metadata 三件套);dict 是内部形态,
      递给 SDK 前经 ``_prompt_for_create`` 转对象(创建轨不吃 dict,live 实测);
    - **即时轨**:``propagate_attributes(prompt=…)`` enter 即把官方属性写到
      当前活跃 span、exit 立即 detach(不波及后续 span)——解析已处在 generation
      上下文内(链脚本、嵌套解析)时当场成链。autolog 自动埋点产的 generation
      不经 ``traced_generation``,接力够不着,这类链的可见性由 metadata 三件套
      兜住(#18 双轨保留的原因)。

    只应由 registry/cache 命中调用:兜底态没有平台版本号可链(version=None),
    loader 在该路径也不调本函数——建链与否完全由调用方控制。尽力而为:未启用/
    无活跃 span/SDK 异常一律静默——链接是附加信息,绝不影响解析结果。
    """
    if not _enabled:
        return
    _PENDING_PROMPT_LINK.set({"name": name, "version": version})  # 接力轨先落,不依赖 SDK 成功
    try:
        from langfuse import propagate_attributes

        with propagate_attributes(prompt={"name": name, "version": version}):
            pass
    except Exception as exc:
        logger.debug("Langfuse link_prompt_to_trace 失败(忽略): %s", exc)


# ---------------------------------------------------------------------------
# 手工 span(裸 httpx / SQLAlchemy / DashScope / openai 直连出口)
# ---------------------------------------------------------------------------

# 写入 span 的单个字符串截断上限(简历原文、检索正文等长文本进 trace 会很大,UI 也读不动)
_MAX_TEXT = 2000

# MLflow SpanType 字面量 → Langfuse observation type。
# RERANKER:SDK 无独立类型(锚点确认 as_type 取值集合),归 retriever,
# 以 metadata observation.kind=reranker 区分,检索/重排在 UI 可按 metadata 过滤。
_TYPE_MAP = {
    "RETRIEVER": "retriever",
    "RERANKER": "retriever",
    "EMBEDDING": "embedding",
    "LLM": "generation",
    "CHAT_MODEL": "generation",
    "GENERATION": "generation",
    "WORKFLOW": "span",
    "CHAIN": "span",
    "SPAN": "span",
    "TOOL": "tool",
    "AGENT": "agent",
}


def _as_type(span_type: Any) -> str:
    try:
        return _TYPE_MAP.get(str(span_type).upper(), "span")
    except Exception:
        return "span"


class _NoopSpan:
    """未启用/启动失败时的占位对象,方法签名对齐门面 span,全部静默 no-op。"""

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

    def set_usage(self, usage: Dict[str, int]) -> None:
        pass


_NOOP_SPAN = _NoopSpan()


def _is_disconnect(exc: BaseException) -> bool:
    """客户端断连/任务取消(GeneratorExit、CancelledError)不是业务错误,不记 ERROR。"""
    return isinstance(exc, GeneratorExit) or type(exc).__name__ == "CancelledError"


def usage_from_openai(usage: Any) -> Dict[str, int]:
    """openai usage 对象/字典 → Langfuse usage_details(input/output/total)。"""
    return _usage_from_openai(usage)


def _clip(value: Any) -> Any:
    """递归截断超长字符串,保持 span inputs/outputs 可读且体积可控。"""
    if isinstance(value, str):
        if len(value) <= _MAX_TEXT:
            return value
        return value[:_MAX_TEXT] + f"...[truncated {len(value) - _MAX_TEXT} chars]"
    if isinstance(value, dict):
        return {k: _clip(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clip(v) for v in value]
    return value


class _SpanAdapter:
    """Langfuse observation 的 MLflow LiveSpan 式方法面(门面内部形状)。

    set_inputs/set_outputs → update(input=/output=,自动 _clip);
    set_attribute(s) → 合并写 observation metadata(update(metadata=) 是整字典替换,
    故本地累积后整体重发,多次调用语义与 MLflow 逐个 set 一致);
    set_description → status_message(错误说明);
    set_usage → usage_details(token 计量,平台自动计成本)。
    """

    def __init__(self, observation: Any) -> None:
        self._obs = observation
        self._metadata: Dict[str, Any] = {}

    def set_inputs(self, inputs: Any) -> None:
        self._obs.update(input=_clip(inputs))

    def set_outputs(self, outputs: Any) -> None:
        self._obs.update(output=_clip(outputs))

    def set_attribute(self, key: str, value: Any) -> None:
        if value is None:
            return
        self._metadata[key] = value
        self._obs.update(metadata=dict(self._metadata))

    def set_attributes(self, attributes: Dict[str, Any]) -> None:
        clean = {k: v for k, v in attributes.items() if v is not None}
        if not clean:
            return
        self._metadata.update(clean)
        self._obs.update(metadata=dict(self._metadata))

    def set_description(self, description: str) -> None:
        self._obs.update(status_message=str(description))

    def set_usage(self, usage: Dict[str, int]) -> None:
        clean = {k: int(v) for k, v in (usage or {}).items() if v is not None}
        if clean:
            self._obs.update(usage_details=clean)

    def set_error(self, message: str) -> None:
        self._obs.update(level="ERROR", status_message=message[:500])


def _close_stack_quietly(stack: ExitStack) -> None:
    """打开失败后清栈:已 enter 的层要 detach,清理本身再炸也只能吞。"""
    try:
        stack.close()
    except Exception:
        pass


def _exit_stack_quietly(stack: ExitStack) -> None:
    """按当前正在传播的异常关栈,逐字复刻 with 语句的 __exit__(exc_type, exc, tb)
    语义(lazy CM 手工 enter/exit 时最容易丢的就是这组参数)。"""
    try:
        exc_type, exc_val, exc_tb = sys.exc_info()
        stack.__exit__(exc_type, exc_val, exc_tb)
    except Exception as exc:
        logger.debug("Langfuse observation 退出清理失败(忽略): %s", exc)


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
    """通用手工 span(autolog 时代同款签名;Langfuse 下作为当前 trace 的子 observation)。

    - 图外入口(如 /hr-workflows 端点)无活跃 span 时,本 span 即 trace 根;
      图内则嵌进当前 trace,调用点无需区分;
    - 未启用时 yield _NoopSpan,业务路径零开销、零异常;
    - with 体内抛出的异常记 level=ERROR + status_message 并向上传播,勿吞;
    - RERANKER 落 retriever 类型并以 metadata observation.kind=reranker 区分。
    """
    client = _client if _enabled else None
    if client is None:
        yield _NOOP_SPAN
        return
    as_type = _as_type(span_type)
    kind = str(span_type).upper()
    base_meta: Dict[str, Any] = {}
    if kind == "RERANKER":
        base_meta["observation.kind"] = "reranker"
    binding = _ambient_trace_binding()
    try:
        cm = client.start_as_current_observation(
            name=name,
            as_type=as_type,
            input=_clip(inputs) if inputs is not None else None,
            metadata=base_meta or None,
            trace_context=_binding_trace_context(binding),
        )
    except Exception as exc:
        logger.debug("Langfuse start_as_current_observation 失败(降级忽略): %s", exc)
        yield _NOOP_SPAN
        return
    tag_list = _tags_to_list(tags)
    # 打开降级域(live 门 4 教训 2026-12-11):SDK 是惰性生成器 CM,调用
    # start_as_current_observation 本身永不抛——全部工作在 __enter__ 执行,旧的
    # "创建期 try/except"对 SDK 内部失效,一个载荷错就炸穿业务整链。
    # observation 必须在 binding propagate 上下文内创建:session.id/user.id
    # 经 span_processor.on_start 公开通道落进行属性。
    stack = ExitStack()
    try:
        stack.enter_context(_binding_propagate_cm(binding))
        obs = stack.enter_context(cm)
        _stamp_obs_binding(obs, binding)  # 兜底:公开通道被屏蔽时直写
    except Exception as exc:
        logger.debug("Langfuse traced_span 打开 observation 失败(降级忽略): %s", exc)
        _close_stack_quietly(stack)
        yield _NOOP_SPAN
        return
    if session_id or user or tag_list:
        try:
            from langfuse import propagate_attributes

            pc = propagate_attributes(
                session_id=str(session_id) if session_id else None,
                user_id=str(user) if user else None,
                tags=tag_list or None,
            )
        except Exception:
            pc = None
    else:
        pc = None

    span = _SpanAdapter(obs)
    if pc is not None:
        try:
            pc.__enter__()
        except Exception:
            pc = None
    try:
        yield span
    except BaseException as exc:
        if not _is_disconnect(exc):
            try:
                span.set_error(f"{type(exc).__name__}: {exc}")
            except Exception:
                pass
        raise
    finally:
        if pc is not None:
            try:
                pc.__exit__(None, None, None)
            except Exception:
                pass
        _exit_stack_quietly(stack)


def set_span_outputs(span: Any, outputs: Any) -> None:
    """带截断与容错的 set_outputs。"""
    try:
        span.set_outputs(_clip(outputs))
    except Exception:
        pass


def set_span_attributes(span: Any, attributes: Dict[str, Any]) -> None:
    """批量 set_attribute,容错;值为 None 的键会被跳过。"""
    try:
        clean = {k: v for k, v in attributes.items() if v is not None}
        if clean:
            span.set_attributes(clean)
    except Exception:
        pass


@contextmanager
def traced_generation(
    name: str,
    *,
    model: Optional[str] = None,
    inputs: Optional[Any] = None,
    prompt: Optional[Dict[str, Any]] = None,
) -> Iterator[Any]:
    """LLM 出口手工 generation(裸 openai SDK,Langfuse 无 autolog 可用)。

    用法::

        with traced_generation("llm.generate_response", model=m, inputs=messages) as span:
            resp = await client.chat.completions.create(...)
            span.set_outputs(resp.choices[0].message.content)
            span.set_usage(_usage_from_openai(resp.usage))

    prompt 链接(#19):显式 ``prompt={"name","version"}`` 最优先;未传时消费
    ``link_prompt_to_trace`` 留下的接力位——生产链"load_prompt 在本 generation
    之前被调"的形状由此原生成链(consume-once,不会波及不相干的后续 generation)。

    未启用时 yield _NoopSpan;业务异常记 ERROR 并传播;观测自身开/关失败一律
    降级 _NoopSpan/静默清理——观测性不得炸业务(live 门 4 教训,见打开降级域)。
    """
    client = _client if _enabled else None
    if client is None:
        _consume_pending_prompt_link()  # 未启用也要清接力位,防跨请求残留
        yield _NOOP_SPAN
        return
    binding = _ambient_trace_binding()
    relay = _consume_pending_prompt_link()  # 无条件消费:显式 prompt 在场也要清接力位
    link = prompt if prompt is not None else relay
    try:
        cm = client.start_as_current_observation(
            name=name,
            as_type="generation",
            model=model,
            input=_clip(inputs) if inputs is not None else None,
            trace_context=_binding_trace_context(binding),
            prompt=_prompt_for_create(link),  # SDK 5.3.0 一等公民:generation 创建处直挂原生 prompt 链接
            # (创建轨不吃裸 dict——live 门 4 实测,转换与非法值丢弃见 _prompt_for_create)
        )
    except Exception as exc:
        logger.debug("Langfuse traced_generation 创建失败(降级忽略): %s", exc)
        yield _NOOP_SPAN
        return
    # 打开降级域:同 traced_span,惰性 CM 的故障在 enter 不在创建;
    # generation 在 binding propagate 上下文内创建,session/user 走公开通道。
    stack = ExitStack()
    try:
        stack.enter_context(_binding_propagate_cm(binding))
        obs = stack.enter_context(cm)
        _stamp_obs_binding(obs, binding)  # 兜底:公开通道被屏蔽时直写
        span = _SpanAdapter(obs)
    except Exception as exc:
        logger.debug("Langfuse traced_generation 打开 generation 失败(降级忽略): %s", exc)
        _close_stack_quietly(stack)
        yield _NOOP_SPAN
        return
    try:
        yield span
    except BaseException as exc:
        if not _is_disconnect(exc):
            try:
                span.set_error(f"{type(exc).__name__}: {exc}")
            except Exception:
                pass
        raise
    finally:
        _exit_stack_quietly(stack)


def _usage_from_openai(usage: Any) -> Dict[str, int]:
    """openai usage 对象/字典 → Langfuse usage_details(input/output/total)。"""
    if not usage:
        return {}
    out: Dict[str, int] = {}
    for attr, key in (
        ("prompt_tokens", "input"),
        ("completion_tokens", "output"),
        ("total_tokens", "total"),
    ):
        val = usage.get(attr) if isinstance(usage, dict) else getattr(usage, attr, None)
        if val is None:
            continue
        try:
            out[key] = int(val)
        except (TypeError, ValueError):
            continue
    return out


# ---------------------------------------------------------------------------
# 脱敏(已知坑 #1:钩子异常 = 整批导出静默丢弃 → 必须 fail-open)
# ---------------------------------------------------------------------------

# 中国大陆手机号 / 18 位身份证 / 邮箱。顺序:身份证先于手机号,
# 避免 18 位号码中的出生年段子串(如 19900101000…)被手机号规则误伤。
_RE_ID_CARD = re.compile(
    r"(?<!\d)\d{6}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_RE_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_RE_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_MASK_RULES = (
    (_RE_ID_CARD, "[已脱敏:身份证]"),
    (_RE_PHONE, "[已脱敏:手机号]"),
    (_RE_EMAIL, "[已脱敏:邮箱]"),
)


def _mask_text(text: str) -> str:
    for pattern, placeholder in _MASK_RULES:
        text = pattern.sub(placeholder, text)
    return text


def _mask_json_value(value: Any) -> Any:
    if isinstance(value, str):
        return _mask_text(value)
    if isinstance(value, dict):
        return {k: _mask_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_json_value(v) for v in value]
    return value


def _mask_attr_value(raw: str) -> str:
    """单条 OTel 字符串属性 → 脱敏后文本。

    v5 里 metadata/input/output 属性值为 JSON 编码(官方 masking 文档),
    先 loads 递归打码再 dumps 往返;解析失败(纯文本属性)直接正则打码。
    数字标量不打码(token 用量等纯数字属性防误伤)。
    """
    try:
        decoded = json.loads(raw)
    except Exception:
        return _mask_text(raw)
    if isinstance(decoded, (dict, list, str)):
        masked = _mask_json_value(decoded)
        if masked == decoded:
            return raw
        return json.dumps(masked, ensure_ascii=False)
    return raw


def _mask_otel_spans(*, params: Any) -> Optional[Any]:
    """Langfuse mask_otel_spans 钩子:导出批内逐 span 打码,任何异常返回 None(不改)。

    返回 None=整批原样导出;返回 MaskOtelSpansResult(span_patches=稀疏补丁)。
    绝不能抛:抛异常/非法返回 = 该批 trace 静默丢弃(表现与"没接上"一样)。
    """
    try:
        from langfuse.types import MaskOtelSpansResult, OtelSpanPatch

        patches: Dict[Any, Any] = {}
        for identifier, span in (params.spans or {}).items():
            replacements: Dict[str, Any] = {}
            for key, value in (getattr(span, "attributes", None) or {}).items():
                if isinstance(value, str):
                    masked = _mask_attr_value(value)
                    if masked != value:
                        replacements[key] = masked
            if replacements:
                patches[identifier] = OtelSpanPatch(set_attributes=replacements)
        if not patches:
            return None
        return MaskOtelSpansResult(span_patches=patches)
    except Exception as exc:
        logger.debug("mask_otel_spans 异常,fail-open 放行本批(不脱敏好过丢 trace): %s", exc)
        return None


# ---------------------------------------------------------------------------
# P1:Dify 工作流埋点(装饰器语义不变,内部换 Langfuse)
# ---------------------------------------------------------------------------

def trace_embedding(fn):
    """手工 embedding observation:包 LLMService.generate_embedding(裸 httpx)。

    输入记原文与模型名;输出向量本体对 UI 无意义,只记维度与前 8 维预览。
    """

    @functools.wraps(fn)
    async def wrapper(self, text: str, *args, **kwargs):
        if not _enabled:
            return await fn(self, text, *args, **kwargs)

        with traced_span(
            "generate_embedding", "EMBEDDING",
            inputs={"text": text, "model": getattr(self, "embedding_model", None)},
        ) as span:
            vector = await fn(self, text, *args, **kwargs)
            values = vector or []
            set_span_outputs(
                span,
                {
                    "model": getattr(self, "embedding_model", None),
                    "dimensions": len(values),
                    "preview": values[:8],
                },
            )
            return vector

    return wrapper


def _set_dify_token_usage(span: Any, usage: Optional[Dict[str, Any]]) -> None:
    """把 Dify usage 写成标准 usage_details(input/output/total),平台可见成本。"""
    if not usage:
        return
    try:
        span.set_usage({
            "input": usage.get("prompt_tokens"),
            "output": usage.get("completion_tokens"),
            "total": usage.get("total_tokens"),
        })
    except Exception:
        pass


def trace_dify_sync(fn):
    """DifyService.call_workflow_sync 装饰器:裸 httpx 的 blocking 调用补 WORKFLOW span。

    输入记 workflow_type/query/additional_inputs(长文本自动截断);
    输出从 blocking 响应里提取 answer/metadata.usage/message_id;
    conversation_id 优先用入参,入参为空时回填响应返回的会话 ID(图形外入口靠它聚合)。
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
    """DifyService.call_workflow_stream 装饰器:SSE 透传的同时旁路聚合,收尾写进 span。

    从透传的 chunk 里解析:message 事件累计 answer 增量、message_end 取 usage/conversation_id、
    workflow_finished 取终态与 total_tokens、error 事件记错误信息。只做解析,不改透传内容。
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
