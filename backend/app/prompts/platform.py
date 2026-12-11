"""Langfuse Prompt Registry 共用边界(Issue #19 / ADR 0004)。

registry 面有三处触碰平台,client 构造与形状归一只留这一份:

- ``loader._fetch_from_registry``:运行时三级解析的 registry 层
  (必须 ``cache_ttl_seconds=0`` 旁路 SDK 内建缓存,自建 TTL 仍是唯一权威);
- ``sync.run_check/run_sync/run_promote``:发布与体检(失联必须炸,与运行时
  "回退不阻断"纪律相反);
- tests/scripts 的活体门与链路脚本。

**client 与 trace 门面解耦**:observability 门面启用时复用同一 Langfuse 实例
(SDK 的 resource manager 本就以 public_key 为键单例,两建也只是多一个壳),
未启用时按 ``LANGFUSE_*`` 配置自造——registry 开关(``LANGFUSE_PROMPTS_ENABLED``)
与 trace 开关(``LANGFUSE_ENABLED``)互不支配,延续 MLflow 时代的解耦语义。

**读回形状归一**(SDK 5.3.0 实测):``ChatPromptClient.prompt`` 的条目带多余键
(``{"type":"message","role","content"}``),还可能出现 placeholder 条目
(``{"type":"placeholder","name"}``)。送进 ``template_sha256`` / 渲染器之前必须
收敛回 catalog 形状(``{"role","content"}``),否则每次 sync 都报假漂移;
placeholder 原样保留——catalog 形状表达不了的结构差异,正该被一致性门揪出来。
"""
from __future__ import annotations

import threading
from typing import Any, Dict, List, Mapping, Optional, Union

from app.core.config import settings

__all__ = [
    "RESERVED_PROMPT_NAMES",
    "get_client",
    "reset_client",
    "normalize_prompt_payload",
    "prompt_wire_type",
    "validate_prompt_name",
    "is_prompt_not_found",
]

# ---- client 单例(与 observability 的 trace 门面 client 分离) ----

_client: Any = None
_client_lock = threading.Lock()


def get_client() -> Any:
    """registry 面的 Langfuse client(懒建;配置缺失抛 RuntimeError)。

    trace 门面已启用时直接复用其实例:同一 project/key 下 SDK 内部资源共享,
    且 sync 的 create/update 会经 resource manager 失效 prompt 缓存,单实例更干净。
    """
    from app.core import observability

    client = observability.get_client()
    if client is not None:
        return client
    global _client
    with _client_lock:
        if _client is None:
            _client = _build_client()
        return _client


def _build_client() -> Any:
    missing = [
        key
        for key, value in (
            ("LANGFUSE_PUBLIC_KEY", settings.LANGFUSE_PUBLIC_KEY),
            ("LANGFUSE_SECRET_KEY", settings.LANGFUSE_SECRET_KEY),
            ("LANGFUSE_BASE_URL", settings.LANGFUSE_BASE_URL),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(
            "Langfuse registry 不可用:缺少配置 " + ", ".join(missing) + "(见 backend/.env)"
        )
    from langfuse import Langfuse

    return Langfuse(
        public_key=settings.LANGFUSE_PUBLIC_KEY,
        secret_key=settings.LANGFUSE_SECRET_KEY,
        base_url=settings.LANGFUSE_BASE_URL,
        environment=settings.LANGFUSE_ENVIRONMENT or "development",
    )


def reset_client() -> None:
    """丢弃自建的 registry client(测试隔离/轮换 key 后重建用)。"""
    global _client
    with _client_lock:
        _client = None


# ---- 形状归一 ----


def normalize_prompt_payload(
    prompt: Union[str, List[Any]],
) -> Union[str, List[Dict[str, str]]]:
    """平台读回载荷 → catalog 形状(str 或 ``[{"role","content"}]``)。

    - str 原样返回(text prompt);
    - 带 role 的 message 条目收敛为 ``{"role","content"}``(剔掉 ``"type":"message"``
      等多余键——canonical hash 对多余键敏感,不归一即假漂移);
    - placeholder 等无 role 条目**原样保留**:兜底渲染会因形状不符回退、一致性门
      会报漂移,这是期望行为,不该被"归一"掩盖成真源表达不了的结构;
    - 载荷本身类型不对(list 里混非 Mapping 等)抛 TypeError:loader 边界捕获后
      按回退纪律处理,sync 侧上抛显性失败。
    """
    if isinstance(prompt, str):
        return prompt
    if not isinstance(prompt, (list, tuple)):
        raise TypeError(f"registry 载荷形状不符(期望 str 或 list): {type(prompt).__name__}")
    out: List[Dict[str, str]] = []
    for entry in prompt:
        if not isinstance(entry, Mapping):
            raise TypeError(f"registry message 条目非映射: {entry!r}")
        if "role" in entry and "content" in entry:
            out.append({"role": str(entry["role"]), "content": str(entry["content"])})
        else:
            out.append(dict(entry))  # placeholder/未知条目:原样,让守卫去判
    return out


def prompt_wire_type(template: Union[str, List[Any]]) -> str:
    """create_prompt 的 ``type`` 参数:messages 骨架=chat,文本片段=text。"""
    return "chat" if isinstance(template, list) else "text"


# ---- 名字形状校验(ADR 0004:sync 增补) ----

# Langfuse 保留名:命中会让 UI 路由/API 寻址歧义(实测 35 个点分名不撞,防的是后人)
RESERVED_PROMPT_NAMES = frozenset({"new", "metrics", "prompt-detail"})


def validate_prompt_name(name: str) -> None:
    """prompt 名形状闸门;不合法抛 ValueError(点名原因)。

    点分名(``jd.generate_query``)实测服务端合法,不在禁止之列;这里只拦
    ADR 0004 列出的四类:``|``(解析分隔符)、HTML 样式字符、首尾 ``/``、保留名。
    """
    if not isinstance(name, str) or not name:
        raise ValueError("prompt 名必须是非空字符串")
    if "|" in name:
        raise ValueError(f"prompt 名不得含 `|`(注入解析的分隔符): {name!r}")
    if "<" in name or ">" in name:
        raise ValueError(f"prompt 名不得含 HTML 样式字符 < 或 >: {name!r}")
    if name.startswith("/") or name.endswith("/"):
        raise ValueError(f"prompt 名不得以 / 开头或结尾(URL 寻址歧义): {name!r}")
    if name.lower() in RESERVED_PROMPT_NAMES:
        raise ValueError(f"prompt 名撞上 Langfuse 保留名: {name!r}")


# ---- "未注册"判定 ----


def is_prompt_not_found(exc: BaseException) -> bool:
    """Langfuse 对"prompt 名/版本/label 不存在"的结构化判定。

    SDK 抛 ``langfuse.api.commons.errors.not_found_error.NotFoundError``
    (``ApiError`` 子类,``status_code=404``);按 status_code 鸭子判定,
    不硬依赖导入路径(fern 模块位置是内部结构)。其余异常宁可上抛——
    失联/鉴权失败绝不冒充"未注册"。
    """
    return getattr(exc, "status_code", None) == 404


def get_prompt_raw(
    client: Any,
    name: str,
    *,
    version: Optional[int] = None,
    label: Optional[str] = None,
) -> Any:
    """低层读取(旁路 SDK 缓存),返回 SDK PromptClient 原物。

    loader/sync 共用的唯一 get 姿势:``cache_ttl_seconds=0`` 在这里钉死
    (Issue #19 AC1),调用点不再各传各的。
    """
    if version is not None and label is not None:
        raise ValueError("version 与 label 二选一")
    return client.get_prompt(name, version=version, label=label, cache_ttl_seconds=0)
