"""套件的环境开关与异常分类口径（conftest 与测试共用，避免测试反向 import conftest）。"""
from __future__ import annotations

import os
from typing import Optional

ENV_LIVE = "EVAL_RUN_LIVE_DIFY"
ENV_CASES_FILE = "DIFY_EVAL_CASES_FILE"
ENV_CASES_SOURCE = "DIFY_EVAL_CASES_SOURCE"
ENV_PROBE_TIMEOUT = "DIFY_EVAL_PROBE_TIMEOUT"
ENV_INFRA_STATUSES = "DIFY_EVAL_INFRA_STATUSES"
ENV_DISABLE_JUDGE = "EVAL_DISABLE_JUDGE"
ENV_KEEP_PLUGIN = "DIFY_EVAL_KEEP_DEEPEVAL_PLUGIN"

# 默认把 5xx/429 视作基础设施抖动（skip）；400/401/403/404 是配置或用例契约问题（fail）。
DEFAULT_INFRA_STATUSES = frozenset({429, 500, 502, 503, 504})
_TRUE = {"1", "true", "yes", "on"}

# 连通性探测的三分类：ok 真跑；unreachable 整组 skip；misconfigured 必须红
PROBE_OK = "ok"
PROBE_UNREACHABLE = "unreachable"
PROBE_MISCONFIGURED = "misconfigured"


def truthy(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in _TRUE


def flag(name: str, default: Optional[str] = None) -> bool:
    return truthy(os.getenv(name, default))


def infra_statuses() -> frozenset:
    raw = os.getenv(ENV_INFRA_STATUSES)
    if not raw:
        return DEFAULT_INFRA_STATUSES
    parsed = {int(part) for part in raw.replace(";", ",").split(",") if part.strip().isdigit()}
    return frozenset(parsed) or DEFAULT_INFRA_STATUSES


def skip_unless_live() -> bool:
    """是否需要真实 Dify：未开开关时返回 False（由调用方 skip）。"""
    return flag(ENV_LIVE)


def classify_status(status: Optional[int]) -> str:
    """HTTP 状态的统一口径：<400 正常；抖动集合内算基础设施问题（skip）；其余算配置/契约错误（fail）。

    探测与单条调用共用它，保证「同一类错误不会一处 skip 一处 fail」。
    """
    code = int(status or 0)
    if code < 400:
        return PROBE_OK
    return PROBE_UNREACHABLE if code in infra_statuses() else PROBE_MISCONFIGURED
