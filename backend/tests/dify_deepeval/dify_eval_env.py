"""套件的环境开关与异常分类口径（conftest 与测试共用，避免测试反向 import conftest）。

Prompt A/B（Issue #7 接缝 ③）在本模块：``PROMPT=name@ref[,…]`` 注入经
``preflight_prompt_pins`` 显性预检（畸形/未知名/版本不可达一律 ``EvalSetupError``，
由 conftest 翻成 ``pytest.UsageError``——配置问题必须红，静默兜底冒充钉过的版本
比不跑更有害）；``init_eval_mlflow`` 把 A/B trace 挂进评估专用实验
（``{MLFLOW_EXPERIMENT_NAME}-deepeval``，与业务 trace 隔离）；``eval_trace`` 给每条
用例一条 trace（标签带用例 id 与注入/解析版本，AC1 的可比对记录）。
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

from app.prompts.loader import PROMPT_PIN_ENV as ENV_PROMPT  # 注入环境变量名单一定义在 loader

ENV_LIVE = "EVAL_RUN_LIVE_DIFY"
ENV_CASES_FILE = "DIFY_EVAL_CASES_FILE"
ENV_CASES_SOURCE = "DIFY_EVAL_CASES_SOURCE"
ENV_PROBE_TIMEOUT = "DIFY_EVAL_PROBE_TIMEOUT"
ENV_INFRA_STATUSES = "DIFY_EVAL_INFRA_STATUSES"
ENV_DISABLE_JUDGE = "EVAL_DISABLE_JUDGE"
ENV_KEEP_PLUGIN = "DIFY_EVAL_KEEP_DEEPEVAL_PLUGIN"

# Prompt A/B（T6）：ENV_PROMPT=注入串名（loader.PROMPT_PIN_ENV 单源，见文件头 import）；
# EVAL_MLFLOW_TRACE=无注入也开评估 trace；
# EVAL_MLFLOW_EXPERIMENT=覆盖实验名（默认 {MLFLOW_EXPERIMENT_NAME}-deepeval）
ENV_EVAL_TRACE = "EVAL_MLFLOW_TRACE"
ENV_EVAL_EXPERIMENT = "EVAL_MLFLOW_EXPERIMENT"
EVAL_EXPERIMENT_SUFFIX = "-deepeval"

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


# ------------------------------------------------------- Prompt A/B（T6，Issue #7）


class EvalSetupError(RuntimeError):
    """评估 A/B 装配失败：PROMPT 注入畸形/名字未登记/钉的版本不可达，或 mlflow
    无法指向评估实验。属配置问题——conftest 翻成 pytest.UsageError，整场会话显性红。"""


_prompt_versions: Dict[str, str] = {}  # preflight 产物：{name: "name@vN"}（实际钉到的版本）
_mlflow_active = False  # eval_trace 是否生效（init_eval_mlflow 成功后为 True）


def eval_experiment_name() -> str:
    """A/B trace 归属的实验：评估专用，与业务主实验隔离（tag `_mlflow_experiment_ids`
    按活跃实验追加，不隔离会污染业务实验的 prompt×实验视图）。"""
    override = (os.getenv(ENV_EVAL_EXPERIMENT) or "").strip()
    if override:
        return override
    from app.core.config import settings

    return f"{settings.MLFLOW_EXPERIMENT_NAME}{EVAL_EXPERIMENT_SUFFIX}"


def eval_mlflow_active() -> bool:
    return _mlflow_active


def prompt_versions() -> Dict[str, str]:
    return dict(_prompt_versions)


def preflight_prompt_pins() -> Dict[str, str]:
    """PROMPT 注入预检：解析 → 名字已登记 → 每个名字真实解析到 registry 版本。

    返回 ``{name: "name@vN"}``（别名注入也记录解析出的数值版本，A/B 报告里是
    硬证据）并缓存进模块状态；无注入返回 {}。任何不成立抛 ``EvalSetupError``——
    loader 对注入失联的纪律是「回退 + pinned 留痕」（业务不破），评估侧据此判
    A/B 无效必须红，绝不能拿着兜底常量当某个版本的成绩。
    """
    global _prompt_versions
    _prompt_versions = {}
    raw = (os.getenv(ENV_PROMPT) or "").strip()
    if not raw:
        return {}
    from app.prompts.catalog import PROMPTS
    from app.prompts.loader import SOURCE_FALLBACK, load_prompt, parse_prompt_pins

    try:
        pins = parse_prompt_pins(raw)
    except ValueError as exc:
        raise EvalSetupError(str(exc)) from exc
    unknown = [n for n in pins if n not in PROMPTS]
    if unknown:
        raise EvalSetupError(f"{ENV_PROMPT} 注入的名字未在 catalog 登记：{unknown}")
    resolved: Dict[str, str] = {}
    for name, ref in pins.items():
        rp = load_prompt(name)  # 注入在 loader 内压过白名单与默认别名
        if rp.source == SOURCE_FALLBACK or rp.version is None or not rp.pinned:
            raise EvalSetupError(
                f"{name}@{ref} 未能从 registry 解析（失联/版本不存在/别名未晋升，"
                f"实得 source={rp.source} version={rp.version}）——MLflow server 起了吗？"
                f"该版本注册了吗？"
            )
        resolved[name] = f"{name}@v{rp.version}"
    _prompt_versions = resolved
    return resolved


def init_eval_mlflow() -> None:
    """把进程指向评估专用实验并激活 eval_trace（幂等）。

    置 ``loader._tracking_uri_set``：loader 首次取数时才会自行 set 业务主实验，
    评估侧先设好，registry 命中的 `_mlflow_experiment_ids` 就只进 -deepeval 实验
    （p3–p5 演练脚本同款钉法）。任何 mlflow 异常原样上抛，由 conftest 判红。
    """
    global _mlflow_active
    if _mlflow_active:
        return
    import mlflow
    from app.core.config import settings
    from app.prompts import loader

    mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
    mlflow.set_experiment(eval_experiment_name())
    loader._tracking_uri_set = True
    _mlflow_active = True


@contextmanager
def eval_trace(case_id: str) -> Iterator[Any]:
    """AC1 载体：一条用例 = 一条 trace（span `dify_eval:{case_id}`）。

    #19 换轨注记：linkedPrompts 机制已删——prompt 的 trace 可见性现走 Langfuse
    侧（原生 prompt 链接 + metadata 三件套，见 app/core/observability.py）。MLflow
    侧本 trace 仍给 `eval_case_id`/`eval_prompt_pin`/`eval_prompt_versions` 标签，
    两轮 A/B 按标签筛同一用例可比对；本 shim 整体重写为 Langfuse 归 PR-3
    （plan §3）。未激活时原样透传（离线默认路径零 mlflow 触碰，纪律不变）。
    """
    if not _mlflow_active:
        yield None
        return
    import mlflow

    with mlflow.start_span(name=f"dify_eval:{case_id}") as span:
        mlflow.update_current_trace(
            tags={
                "eval_case_id": case_id,
                "eval_prompt_pin": (os.getenv(ENV_PROMPT) or "").strip() or "(none)",
                "eval_prompt_versions": json.dumps(
                    _prompt_versions, ensure_ascii=False, sort_keys=True
                ),
            }
        )
        yield span  # skip/失败的异常照常上抛给 pytest；with 退出即 span.end()


def prompt_meta_section() -> Dict[str, Any]:
    """报告 _meta.prompt 段：两轮 A/B 报告的差异应只剩 resolved_versions 与分数。"""
    return {
        "injection": (os.getenv(ENV_PROMPT) or "").strip() or None,
        "resolved_versions": dict(_prompt_versions),
        "mlflow_experiment": eval_experiment_name() if _mlflow_active else None,
    }


def flush_eval_traces() -> Optional[str]:
    """把异步 tracing 队列里的评估 trace 落盘（worker 退出前调，返回失败说明或 None）。

    不抛异常：落盘失败只影响 UI 里缺几条证据，不该把已跑完的用例改判失败。
    """
    if not _mlflow_active:
        return None
    try:
        import mlflow

        mlflow.flush_trace_async_logging()
        return None
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
