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

评估注入(T6,接缝 ③):环境变量 ``PROMPT=name@version|别名[,…]`` 把指定名字
钉到 registry 的具体版本/别名——**旁路分组白名单、压过默认别名**,评估套件据此
对同一 prompt 的不同版本各跑一轮产出可比对的 A/B 记录(trace 带版本标签)。
注入失联/版本缺失仍守"回退不阻断"纪律:WARNING + 兜底常量,但
``ResolvedPrompt.pinned=True`` 留痕,评估侧 preflight 据此判 A/B 无效(红),
绝不让静默兜底冒充钉过的版本。业务进程**不要**在 .env 里设 ``PROMPT``。

动态数据块经 ``{{slot}}`` 槽位由调用方传入(ADR 0003);渲染由本模块统一做,
不再经 LangChain prompt 模板载体。调用点一律走带守卫的入口(``render_text_safe`` /
``render_messages_safe`` / ``message_text_safe`` / ``system_prompt_text``):registry
内容形状不符(槽位集增减、角色序变化)→ WARNING + 按兜底常量重渲染,渲染异常绝不
打到业务。
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

from app.core.config import settings
from app.core.observability import record_prompt_source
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
    pinned: bool = False  # 本次解析目标来自 PROMPT 注入(T6 评估 A/B)


# ---- 评估注入(T6):PROMPT=name@version|别名[,…] → 指定名字钉到具体版本 ----

PROMPT_PIN_ENV = "PROMPT"
_PIN_ENTRY_RE = re.compile(r"^([A-Za-z0-9_.\-]+)@([A-Za-z0-9_.\-]+)$")
_pin_warned_raws: Set[str] = set()  # 畸形注入每种原文只 WARNING 一次,防每请求刷屏


def parse_prompt_pins(raw: str) -> Dict[str, str]:
    """纯解析 ``PROMPT`` 注入串为 ``{name: ref}``;畸形条目或同名重复抛 ValueError。

    ref 为 registry 版本号(纯数字)或别名;逗号/分号分隔。名字必须过
    ``prompt_group`` 两级形状校验——把 ``bare@2`` 这类手误也归入畸形条目,
    让评估侧 preflight 显性报错而不是静默不生效。同一名字出现两条同样显性拒绝:
    A/B 的版本证据要求每名字唯一,静默 last-wins 会让"我以为钉的是 v1"变成
    拿 v2 的成绩。
    """
    pins: Dict[str, str] = {}
    errors: List[str] = []
    dupes: List[str] = []
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        m = _PIN_ENTRY_RE.match(part)
        if m is None:
            errors.append(part)
            continue
        name, ref = m.group(1), m.group(2)
        try:
            prompt_group(name)
        except ValueError:
            errors.append(part)
            continue
        if name in pins:
            dupes.append(part)
            continue
        pins[name] = ref
    if errors:
        raise ValueError(
            f"{PROMPT_PIN_ENV} 注入格式错误(应为 name@version|别名,逗号分隔): {errors}"
        )
    if dupes:
        raise ValueError(
            f"{PROMPT_PIN_ENV} 同一名字重复注入(每个名字只允许一条,避免静默覆盖): {dupes}"
        )
    return pins


def _active_pins() -> Dict[str, str]:
    """当前进程的注入表。畸形值按无钉处理并 WARNING(loader 不破业务纪律);
    评估侧要用 ``parse_prompt_pins`` 原函数显性报错(preflight),勿用本函数。"""
    raw = os.environ.get(PROMPT_PIN_ENV, "")
    if not raw.strip():
        return {}
    try:
        return parse_prompt_pins(raw)
    except ValueError as exc:
        if raw not in _pin_warned_raws and len(_pin_warned_raws) < 16:
            _pin_warned_raws.add(raw)
            logger.warning("忽略畸形的 %s 注入(评估 A/B 请检查格式): %s", PROMPT_PIN_ENV, exc)
        return {}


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

    ``alias`` 位对 URI 模板 ``prompts:/{name}@{ref}`` 而言可以是别名,也可以是
    纯数字版本号(PROMPT 注入路径直接钉版本)。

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


def _fallback(spec: PromptSpec, alias: str, pinned: bool = False) -> ResolvedPrompt:
    return ResolvedPrompt(
        name=spec.name, alias=alias, version=None,
        source=SOURCE_FALLBACK, template=spec.template, pinned=pinned,
    )


def _record(resolved: ResolvedPrompt) -> ResolvedPrompt:
    """过渡件(Issue #18):解析结果写进当前 observation 的 trace metadata
    (prompt.name/version/source),registry 换轨前后 trace 都可追溯;无活跃
    span/未启用时门面自动 no-op。"""
    record_prompt_source(
        name=resolved.name, version=resolved.version, source=resolved.source
    )
    return resolved


def load_prompt(
    name: str,
    alias: Optional[str] = None,
    cache_ttl_seconds: Optional[float] = None,
) -> ResolvedPrompt:
    """按三级解析取 prompt(ADR 0002)。

    Args:
        name: catalog 已登记的名字(引用 ``app.prompts.catalog`` 常量,勿裸拼)。
        alias: 解析的 registry 别名,默认 ``MLFLOW_PROMPTS_ALIAS``(= @production);
            被 ``PROMPT`` 注入钉过该名字时,注入的 ref 压过这里一切取值。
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
    pin = _active_pins().get(name)
    pinned = pin is not None
    if pin is not None:  # 直接判空以便类型收窄;语义就是 pinned
        alias = pin  # 注入=操作者显式指令:旁路白名单、压过默认与显式别名
    if not pinned and not _whitelist_allows(name):
        return _record(_fallback(spec, alias))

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
        return _record(cached)

    try:
        fetched = _fetch_from_registry(name, alias)
    except Exception as exc:
        logger.warning(
            "Prompt registry 解析失败,回退兜底常量%s: name=%s alias=%s (%s: %s)",
            "(PROMPT 注入的版本不可达/不存在,A/B 无效)" if pinned else "",
            name, alias, type(exc).__name__, exc,
        )
        return _record(_fallback(spec, alias, pinned=pinned))

    resolved = ResolvedPrompt(
        name=name, alias=alias, version=fetched.version,
        source=SOURCE_REGISTRY, template=fetched.template, pinned=pinned,
    )
    logger.info("Prompt registry 命中: %s@%s -> v%s%s", name, alias, fetched.version,
                "(注入)" if pinned else "")
    if ttl > 0:
        with _cache_lock:
            _cache[key] = (_now() + ttl, resolved)
    return _record(resolved)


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


def _single_message_text(
    resolved: ResolvedPrompt, variables: Optional[Mapping[str, Any]], *, role: str
) -> str:
    """要求模板为"单条 role message"形状并取其文本;形状不符抛 ValueError。"""
    messages = render_messages(resolved, variables)
    picked = [m["content"] for m in messages if m["role"] == role]
    if len(messages) != 1 or len(picked) != 1:
        raise ValueError(
            f"{resolved.name} 模板非单条 {role} message 形状(实际 {len(messages)} 条),"
            "调用点应改用 render_messages 按完整形状取用"
        )
    return picked[0]


# ---- 带形状守卫的渲染(T3 调用点入口) ----


def _declared_slots(template: Union[str, List[Dict[str, str]]]) -> Set[str]:
    """模板声明的 {{slot}} 名集合(str 片段或 messages 骨架均查)。"""
    if isinstance(template, str):
        return set(_SLOT_RE.findall(template))
    declared = set()
    for m in template:
        declared.update(_SLOT_RE.findall(str(m.get("content", ""))))
    return declared


def _check_slots(template: Union[str, List[Dict[str, str]]], variables: Mapping[str, Any]) -> None:
    """声明槽位集必须与调用点数据块键完全一致。

    只查"缺槽"不够——registry 版被**删**槽时 _fill 会静默丢数据(多余的
    variables 键被无视),所以做双向相等断言:缺=渲染会炸,多=数据会丢,都是形状不符。
    """
    declared = _declared_slots(template)
    if declared != set(variables):
        raise ValueError(
            f"模板槽位集与调用点数据块不符: registry 声明 {sorted(declared)} 调用点提供 {sorted(set(variables))}"
        )


def _render_guarded_pair(
    resolved: ResolvedPrompt,
    variables: Mapping[str, Any],
    render_fn: Callable[[ResolvedPrompt, Mapping[str, Any]], Any],
) -> Tuple[Any, str]:
    """_render_guarded 的本体:返回 (渲染成品, **实发字节来源**)。

    - registry/cache 形状不符 → WARNING + 按 catalog 兜底常量重渲染(ADR 0002);
      回退重渲染时实发来源就地报 SOURCE_FALLBACK,调用点无须复刻判据(T5/AC4);
    - 兜底路径(含白名单直通)不套 try:槽位集与 catalog 不符是代码 bug(catalog 与
      调用点必须同步演进,单测钉住),要炸在开发期而不是静默上线;
    - registry 路径上 render_fn 的任何 TypeError/ValueError/KeyError(形状/槽位集/
      角色序不符,常因有人 UI 直改)都回退,请求绝不中断。
    """
    if resolved.source == SOURCE_FALLBACK:
        return render_fn(resolved, variables), SOURCE_FALLBACK
    try:
        return render_fn(resolved, variables), resolved.source
    except (TypeError, ValueError, KeyError) as exc:
        logger.warning(
            "Prompt registry 内容形状不符,回退兜底常量: name=%s alias=%s version=%s (%s: %s)",
            resolved.name, resolved.alias, resolved.version, type(exc).__name__, exc,
        )
        return render_fn(_fallback(PROMPTS[resolved.name], resolved.alias), variables), SOURCE_FALLBACK


def _render_guarded(
    resolved: ResolvedPrompt,
    variables: Mapping[str, Any],
    render_fn: Callable[[ResolvedPrompt, Mapping[str, Any]], Any],
) -> Any:
    return _render_guarded_pair(resolved, variables, render_fn)[0]


def render_text_safe(
    resolved: ResolvedPrompt, variables: Optional[Mapping[str, Any]] = None
) -> str:
    """render_text + 槽位守卫 + 回退(T3 文本/片段调用点入口)。"""
    variables = variables or {}

    def _render(res: ResolvedPrompt, vars_: Mapping[str, Any]) -> str:
        _check_slots(res.template, vars_)
        return render_text(res, vars_)

    return _render_guarded(resolved, variables, _render)


def render_messages_safe_with_source(
    resolved: ResolvedPrompt,
    variables: Optional[Mapping[str, Any]] = None,
    *,
    roles: Optional[Sequence[str]] = None,
) -> Tuple[List[Dict[str, str]], str]:
    """render_messages_safe 同判据,另报**实发字节来源**(T5/AC4 版本打标入口)。

    守卫转兜底后 ``resolved.source`` 仍记 registry/cache——元数据若照抄解析来源,
    会给没发出去的版本背书。本入口在回退现场就地报实际来源(SOURCE_FALLBACK 或
    registry/cache),调用点无须跨模块复刻槽位/角色判据,守卫判据单点在 loader。
    """
    variables = variables or {}

    def _render(res: ResolvedPrompt, vars_: Mapping[str, Any]) -> List[Dict[str, str]]:
        _check_slots(res.template, vars_)
        msgs = render_messages(res, vars_)
        if roles is not None:
            got = [m["role"] for m in msgs]
            if got != list(roles):
                raise ValueError(f"模板角色序不符: 期望 {list(roles)} 实际 {got}")
        return msgs

    return _render_guarded_pair(resolved, variables, _render)


def render_messages_safe(
    resolved: ResolvedPrompt,
    variables: Optional[Mapping[str, Any]] = None,
    *,
    roles: Optional[Sequence[str]] = None,
) -> List[Dict[str, str]]:
    """render_messages + 槽位/角色序守卫 + 回退(T3 messages 调用点入口)。

    roles: 可选角色序列契约(如 router 的 ("system", "user"));registry 版被改成
    别的往返形状时守卫回退,调用点按下标取用不会错位。
    """
    return render_messages_safe_with_source(resolved, variables, roles=roles)[0]


def message_text_safe(
    resolved: ResolvedPrompt,
    variables: Optional[Mapping[str, Any]] = None,
    *,
    role: str = "user",
) -> str:
    """单条 message 宿主模板 → 填充后文本 + 槽位/形状守卫 + 回退。

    ADR 0003 下宿主模板登记为 chat messages;当调用点只需要其中唯一一条
    (如 chat 兜底的单条 user 骨架,默认 system 由 global.system 承载)时,
    用本入口取文本——registry 版若多出别的消息/换角色,形状守卫回退兜底。
    """
    variables = variables or {}

    def _render(res: ResolvedPrompt, vars_: Mapping[str, Any]) -> str:
        _check_slots(res.template, vars_)
        return _single_message_text(res, vars_, role=role)

    return _render_guarded(resolved, variables, _render)


def system_prompt_text(name: str, variables: Optional[Mapping[str, Any]] = None) -> str:
    """调用点取"默认 system 文本"的一站式入口(T2 的 global.system 形状)。

    registry 内容形状不符(被人在 UI 改坏、或升级后模板变成完整往返形状)时
    回退兜底常量并 WARNING——绝不让渲染异常打到业务请求上。
    """
    resolved = load_prompt(name)
    variables = variables or {}

    def _render(res: ResolvedPrompt, vars_: Mapping[str, Any]) -> str:
        _check_slots(res.template, vars_)
        return _single_message_text(res, vars_, role="system")

    return _render_guarded(resolved, variables, _render)
