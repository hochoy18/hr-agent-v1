"""套件环境与跨目录导入隔离层(与 `tests/jd_parse_deepeval/jd_parse_env.py` 同纪律)。

为什么要有这个文件:
- `dify_eval_env`/`dify_eval_judge` 是裸模块(位于 tests/dify_deepeval/),跨目录裸名
  import 只在 sys.path 注入后的运行期成立——全部跨目录引用收敛到本文件的薄包装
  (调用时才把 dify 目录推进 sys.path,单点、显式、带溯源);
- 测试文件不得 `import conftest`(sys.modules["conftest"] 名额跨目录共享,顺序依赖)。

本套件与 jd_parse 套件的差异:A/B 是**同一次运行内 old/new 双跑**(旧=基线骨架常量,
新=本次改动),不是两轮 `PROMPT=name@ref` 报告比对——旧一行骨架是 MLflow 时代
registry 的账,Langfuse registry 首灌即 PR #15 新骨架(2026-12-12 活体核账;两套
registry 版本号无映射),旧版不在平台、基线只能取代码常量;`PROMPT` 注入支持
(`PROMPT=jd.generate_query@1` + `JD_GENERATE_NEW_FROM_REGISTRY=1` 拿"实发字节"
重验),预检坏了整场红的纪律不变。
"""
from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional, Tuple

_HERE = Path(__file__).resolve().parent
BACKEND_ROOT = _HERE.parents[1]
DIFY_DIR = BACKEND_ROOT / "tests" / "dify_deepeval"

ENV_LIVE = "EVAL_RUN_LIVE_JD_GENERATE"
ENV_LABEL = "JD_GENERATE_LABEL"
ENV_REPORT = "JD_GENERATE_REPORT"
ENV_NEW_FROM_REGISTRY = "JD_GENERATE_NEW_FROM_REGISTRY"
RESULT_KEY = "jd_generate_result"

# 与 dify 套件共用的注入开关(值与 dify_eval_env 一致,改名要同步)
ENV_PROMPT = "PROMPT"
ENV_EVAL_TRACE = "EVAL_LANGFUSE_TRACE"  # #20 换轨;#21 净退场后旧名不再兼容读
ENV_KEEP_PLUGIN = "DIFY_EVAL_KEEP_DEEPEVAL_PLUGIN"
ENV_DISABLE_JUDGE = "EVAL_DISABLE_JUDGE"

# 镜像数据集名(与 dify_eval_env.DATASET_JD_GENERATE 一致,改名要同步)
DATASET_JD_GENERATE = "jd-generate-query"

REPORT_DIR = BACKEND_ROOT / "evals" / "reports"

# 旧版基线骨架 = dify_queries.py 对照注释里被替换掉的一行
# (MLflow 时代 registry 的 @1;Langfuse registry @1 已是新骨架,旧版不在平台)
JD_GENERATE_NAME = "jd.generate_query"


def _ensure_dify_path() -> None:
    if str(DIFY_DIR) not in sys.path:
        sys.path.insert(0, str(DIFY_DIR))


# ---- dify 套件复用面(仅 import,不改动那套) ----

def truthy(value: Optional[str]) -> bool:
    _ensure_dify_path()
    from dify_eval_env import truthy as _f

    return _f(value)


def flag(name: str) -> bool:
    _ensure_dify_path()
    from dify_eval_env import flag as _f

    return _f(name)


def preflight_prompt_pins() -> dict:
    """坏钉法必须整场红(版本诚实);异常原样上抛。"""
    _ensure_dify_path()
    from dify_eval_env import preflight_prompt_pins as _f

    return _f()


def init_eval_langfuse(**kw: Any) -> Optional[str]:
    """挂镜像会话(dataset/items/label…全 kw 透传);返回错误说明或 None,**永不抛**。"""
    _ensure_dify_path()
    from dify_eval_env import init_eval_langfuse as _f

    return _f(**kw)


def mirror_eval_traces(rows: list, summary: Optional[dict] = None) -> Optional[str]:
    _ensure_dify_path()
    from dify_eval_env import mirror_eval_traces as _f

    return _f(rows, summary)


def flush_eval_traces() -> Optional[str]:
    _ensure_dify_path()
    from dify_eval_env import flush_eval_traces as _f

    return _f()


def eval_langfuse_active() -> bool:
    _ensure_dify_path()
    from dify_eval_env import eval_langfuse_active as _f

    return _f()


def eval_mirror_state() -> dict:
    _ensure_dify_path()
    from dify_eval_env import eval_mirror_state as _f

    return _f()


def mirror_error() -> Optional[str]:
    _ensure_dify_path()
    from dify_eval_env import mirror_error as _f

    return _f()


def eval_trace_flag() -> bool:
    _ensure_dify_path()
    from dify_eval_env import eval_trace_flag as _f

    return _f()


def print_mirror_summary(state: Optional[dict], error: Optional[str] = None) -> None:
    _ensure_dify_path()
    from dify_eval_env import print_mirror_summary as _f

    return _f(state, error)


def prompt_meta_section() -> dict:
    _ensure_dify_path()
    from dify_eval_env import prompt_meta_section as _f

    return _f()


def classify_status(status: Optional[int]) -> str:
    _ensure_dify_path()
    from dify_eval_env import classify_status as _f

    return _f(status)


def probe_labels() -> Tuple[str, str, str]:
    """(PROBE_OK, PROBE_UNREACHABLE, PROBE_MISCONFIGURED)。"""
    _ensure_dify_path()
    import dify_eval_env as d

    return d.PROBE_OK, d.PROBE_UNREACHABLE, d.PROBE_MISCONFIGURED


def judge_enabled() -> bool:
    _ensure_dify_path()
    from dify_eval_judge import judge_enabled as _f

    return _f()


def get_judge_model(*, reset: bool = False) -> Any:
    _ensure_dify_path()
    from dify_eval_judge import get_judge_model as _f

    return _f(reset=reset)


def rubric_to_steps(rubric: str) -> list:
    _ensure_dify_path()
    from dify_eval_judge import rubric_to_steps as _f

    return _f(rubric)


def extract_answer(response) -> str:
    """Dify blocking 响应 → answer 文本(dify_eval_cases 单源)。"""
    _ensure_dify_path()
    from dify_eval_cases import extract_answer as _f

    return _f(response)


# ---- 套件自身环境 ----

def live_enabled() -> bool:
    return truthy(os.getenv(ENV_LIVE) or "")


def run_label() -> str:
    return (os.getenv(ENV_LABEL) or "unlabeled").strip()


def report_override_path() -> Optional[Path]:
    raw = (os.getenv(ENV_REPORT) or "").strip()
    return Path(raw) if raw else None


def new_from_registry() -> bool:
    """新版模板取 registry(PROMPT 钉注入或显式开关),默认取代码事实源常量。

    默认走代码常量的原因:套件基线要自闭合可复现——registry 侧"现新版"与事实源
    一致仅由 `sync_prompts.py --check` 漂移门保证(2026-12-12 活体核账:@1 内容
    一致且带 @production);显式打开即拿"实发字节"重验(README 命令 4)。
    """
    if truthy(os.getenv(ENV_NEW_FROM_REGISTRY) or ""):
        return True
    raw = (os.getenv("PROMPT") or "").strip()
    return JD_GENERATE_NAME in raw


def probe_dify() -> Tuple[str, str]:
    """Dify 连通性三分类(ok/unreachable/misconfigured),口径同 dify 套件。"""
    ok, unreachable, misconfigured = probe_labels()
    from app.core.config import settings

    base = (settings.DIFY_BASE_URL or "").rstrip("/")
    if not base or not settings.DIFY_API_KEY:
        return misconfigured, "DIFY_BASE_URL / DIFY_API_KEY 未配置"
    try:
        import httpx

        response = httpx.get(
            f"{base}/parameters",
            headers={"Authorization": f"Bearer {settings.DIFY_API_KEY}"},
            timeout=float(os.getenv("JD_GENERATE_PROBE_TIMEOUT", "10")),
        )
    except Exception as exc:
        return unreachable, f"{type(exc).__name__}: {exc}"
    kind = classify_status(response.status_code)
    if kind == ok:
        return ok, "ok"
    return kind, f"HTTP {response.status_code}"


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def utc_stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")


def git_sha() -> Optional[str]:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=BACKEND_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip() or None
    except Exception:
        return None
