"""运行时 prompt 三级解析:registry → 进程内 TTL 缓存 → 兜底常量(ADR 0002)。

解析语义(接缝 ① 首批单测的全部断言对象):

- **直通**:白名单未命中(``MLFLOW_PROMPTS_ENABLED=False``,或分组不在
  ``MLFLOW_PROMPTS_GROUPS``)→ 直接返回 catalog 兜底常量,零网络、零缓存;
- **命中**:白名单命中且缓存过期 → 走 registry,写入 TTL 缓存;
- **缓存**:白名单命中且缓存未过期 → 直接返回缓存值,不再走网络;
- **回退**:registry 失联 / 名字缺失 / 别名未晋升 → WARNING + 兜底常量,
  请求绝不中断(对齐 observability"基础设施故障不阻断业务"的纪律)。

与 trace 开关(``MLFLOW_ENABLED``)解耦:本模块只在 ``MLFLOW_PROMPTS_ENABLED``
为真时触碰 mlflow,并在首次取数前自行 set_tracking_uri。

trace 链接:registry 命中时 ``mlflow.genai.load_prompt(link_to_model=True)``
会把版本写进当前活跃 span 的 ``mlflow.linkedPrompts``;缓存命中路径由
``_link_prompt_to_active_trace`` 补记同一属性,保证**每条** trace 都能按
prompt 版本分组。链接是附加信息,任何失败静默,绝不影响解析结果。

动态数据块经 ``{{slot}}`` 槽位由调用方传入(ADR 0003);渲染由本模块统一做,
不再经 LangChain prompt 模板载体。
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Union

from app.core.config import settings
from app.prompts.catalog import PROMPTS, PromptSpec, prompt_group

logger = logging.getLogger(__name__)

# 解析来源标识(单测与排障用)
SOURCE_REGISTRY = "registry"  # 本次走了 registry 并命中
SOURCE_CACHE = "cache"        # 进程内 TTL 缓存命中,未走网络
SOURCE_FALLBACK = "fallback"  # 白名单直通或回退,取 catalog 兜底常量


@dataclass(frozen=True)
class ResolvedPrompt:
    """一次解析的完整结果:文本形状 + 版本溯源信息。"""

    name: str
    alias: str
    version: Optional[int]  # 兜底常量时为 None(无 registry 版本)
    source: str  # SOURCE_REGISTRY / SOURCE_CACHE / SOURCE_FALLBACK
    template: Union[str, List[Dict[str, str]]]  # 与 catalog 同形状:文本或 chat messages


@dataclass(frozen=True)
class _RegistryPrompt:
    """``_fetch_from_registry`` 边界的返回载荷(测试以 fake 替换该边界)。"""

    version: int
    template: Union[str, List[Dict[str, str]]]


# ---- TTL 缓存:key=(name, alias) → (过期时刻, 命中 registry 时的解析结果) ----
_cache: Dict[tuple, tuple] = {}
_cache_lock = threading.Lock()
_now = time.monotonic  # 测试 monkeypatch 此别名拨时钟
_tracking_uri_set = False


def clear_prompt_cache() -> None:
    """清空进程内缓存(测试隔离用;运维上等价于重启进程立即重新解析)。"""
    with _cache_lock:
        _cache.clear()


def _whitelist_allows(name: str) -> bool:
    """分组白名单:总开关 + 名字首段 ∈ ``MLFLOW_PROMPTS_GROUPS``。"""
    if not settings.MLFLOW_PROMPTS_ENABLED:
        return False
    groups = {g.strip() for g in settings.MLFLOW_PROMPTS_GROUPS.split(",") if g.strip()}
    return prompt_group(name) in groups


def _ensure_tracking_uri() -> None:
    """prompt 解析与 trace 初始化解耦:首次取数前自行指向 tracking server。

    同时要显式设活跃实验:mlflow 把 load_prompt(link_to_model=True)的使用关系记在
    prompt tag `_mlflow_experiment_ids` 上,按当前活跃实验追加——不设在
    MLFLOW_ENABLED=false 的部署里会落进 Default(0),污染默认实验(同 sync 的坑)。
    实验名只是配置引用,不依赖 trace 开关,解耦语义不变。
    """
    global _tracking_uri_set
    if _tracking_uri_set:
        return
    import mlflow

    mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
    mlflow.set_experiment(settings.MLFLOW_EXPERIMENT_NAME)
    _tracking_uri_set = True


def _fetch_from_registry(name: str, alias: str) -> _RegistryPrompt:
    """registry 边界:mlflow.genai.load_prompt(link_to_model=True)。

    - ``cache_ttl_seconds=0`` 旁路 mlflow 内建缓存——本模块的 TTL 缓存是唯一权威,
      避免两层 60s 叠加成最长 120s 的陈旧窗口;
    - 任何异常(失联/名字缺失/别名未晋升)向上抛,由 ``load_prompt`` 记 WARNING 回退;
    - 活跃 span 内的 linkedPrompts 属性由 mlflow 自行写入。
    """
    import mlflow.genai

    _ensure_tracking_uri()
    pv = mlflow.genai.load_prompt(
        f"prompts:/{name}@{alias}", link_to_model=True, cache_ttl_seconds=0
    )
    if pv is None:  # 防御:allow_missing=False 下理论不达此处
        raise LookupError(f"registry 中不存在 prompts:/{name}@{alias}")
    return _RegistryPrompt(version=int(pv.version), template=pv.template)


def _link_prompt_to_active_trace(name: str, version: int) -> None:
    """缓存命中路径补记 span 的 linkedPrompts 属性(registry 命中由 mlflow 写入)。

    尽力而为:无活跃 span、mlflow 未装/不可达、属性结构变动……一律静默。
    """
    try:
        from mlflow.tracing.constant import SpanAttributeKey
        from mlflow.tracing.fluent import get_current_active_span
        from mlflow.tracing.utils.prompt import update_linked_prompts_tag

        span = get_current_active_span()
        if span is None:
            return
        key = SpanAttributeKey.LINKED_PROMPTS
        # update_linked_prompts_tag 只鸭子访问 .name/.version,无需构造 mlflow 实体
        shim: Any = [SimpleNamespace(name=name, version=version)]
        updated = update_linked_prompts_tag(span.attributes.get(key), shim)
        span.set_attribute(key, updated)
    except Exception as exc:  # pragma: no cover - 附加信息,失败不影响解析
        logger.debug("补记 linkedPrompts 失败(忽略): %s", exc)


def _fallback(spec: PromptSpec, alias: str) -> ResolvedPrompt:
    return ResolvedPrompt(
        name=spec.name, alias=alias, version=None,
        source=SOURCE_FALLBACK, template=spec.template,
    )


def load_prompt(
    name: str,
    alias: Optional[str] = None,
    cache_ttl_seconds: Optional[float] = None,
) -> ResolvedPrompt:
    """按三级解析取 prompt(ADR 0002)。

    Args:
        name: catalog 已登记的名字(引用 ``app.prompts.catalog`` 常量,勿裸拼)。
        alias: 解析的 registry 别名,默认 ``MLFLOW_PROMPTS_ALIAS``(= @production)。
        cache_ttl_seconds: 覆盖 TTL 缓存时长;默认 ``MLFLOW_PROMPTS_CACHE_TTL_SECONDS``
            (60s);0 = 每次直连 registry 不缓存。
    """
    try:
        spec = PROMPTS[name]
    except KeyError:
        raise KeyError(
            f"prompt 名未在 catalog 登记(先在 app/prompts/catalog.py 进表): {name!r}"
        ) from None

    alias = alias or settings.MLFLOW_PROMPTS_ALIAS
    if not _whitelist_allows(name):
        return _fallback(spec, alias)

    ttl = settings.MLFLOW_PROMPTS_CACHE_TTL_SECONDS if cache_ttl_seconds is None else cache_ttl_seconds
    key = (name, alias)
    with _cache_lock:
        entry = _cache.get(key)
        if entry is not None and entry[0] > _now():
            cached = replace(entry[1], source=SOURCE_CACHE)
        else:
            cached = None
    if cached is not None:
        if cached.version is not None:
            _link_prompt_to_active_trace(cached.name, cached.version)
        return cached

    try:
        fetched = _fetch_from_registry(name, alias)
    except Exception as exc:
        logger.warning(
            "Prompt registry 解析失败,回退兜底常量: name=%s alias=%s (%s: %s)",
            name, alias, type(exc).__name__, exc,
        )
        return _fallback(spec, alias)

    resolved = ResolvedPrompt(
        name=name, alias=alias, version=fetched.version,
        source=SOURCE_REGISTRY, template=fetched.template,
    )
    logger.info("Prompt registry 命中: %s@%s -> v%s", name, alias, fetched.version)
    if ttl > 0:
        with _cache_lock:
            _cache[key] = (_now() + ttl, resolved)
    return resolved


# ---- 渲染(MLflow 双花括号槽位,ADR 0003) ----

_SLOT_RE = re.compile(r"\{\{\s*(\w+)\s*\}\}")


def _fill(text: str, variables: Mapping[str, Any]) -> str:
    declared = set(_SLOT_RE.findall(text))
    missing = declared - set(variables)
    if missing:
        raise KeyError(f"模板槽位缺少数据块: {sorted(missing)}")
    return _SLOT_RE.sub(lambda m: str(variables[m.group(1)]), text)


def render_messages(
    resolved: ResolvedPrompt, variables: Optional[Mapping[str, Any]] = None
) -> List[Dict[str, str]]:
    """chat messages 模板 → 填充数据块后的完整往返形状(可直接送 LLM)。"""
    if isinstance(resolved.template, str):
        raise TypeError(f"{resolved.name} 是文本模板(片段),请用 render_text")
    return [
        {"role": m["role"], "content": _fill(m["content"], variables or {})}
        for m in resolved.template
    ]


def render_text(
    resolved: ResolvedPrompt, variables: Optional[Mapping[str, Any]] = None
) -> str:
    """文本模板(片段)→ 填充后的纯文本。"""
    if not isinstance(resolved.template, str):
        raise TypeError(f"{resolved.name} 是 messages 模板,请用 render_messages")
    return _fill(resolved.template, variables or {})


def _single_system_text(
    resolved: ResolvedPrompt, variables: Optional[Mapping[str, Any]]
) -> str:
    """要求模板为"单条 system message"形状并取其文本;形状不符抛 ValueError。"""
    messages = render_messages(resolved, variables)
    systems = [m["content"] for m in messages if m["role"] == "system"]
    if len(messages) != 1 or len(systems) != 1:
        raise ValueError(
            f"{resolved.name} 模板非单条 system message 形状(实际 {len(messages)} 条),"
            "调用点应改用 render_messages 按完整形状取用"
        )
    return systems[0]


def system_prompt_text(name: str, variables: Optional[Mapping[str, Any]] = None) -> str:
    """调用点取"默认 system 文本"的一站式入口(T2 的 global.system 形状)。

    registry 内容形状不符(被人在 UI 改坏、或升级后模板变成完整往返形状)时
    回退兜底常量并 WARNING——绝不让渲染异常打到业务请求上。
    """
    resolved = load_prompt(name)
    if resolved.source == SOURCE_FALLBACK:
        return _single_system_text(resolved, variables)
    try:
        return _single_system_text(resolved, variables)
    except (TypeError, ValueError, KeyError) as exc:
        logger.warning(
            "Prompt registry 内容形状不符,回退兜底常量: name=%s alias=%s version=%s (%s: %s)",
            name, resolved.alias, resolved.version, type(exc).__name__, exc,
        )
        return _single_system_text(_fallback(PROMPTS[name], resolved.alias), variables)
