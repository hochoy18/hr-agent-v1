"""套件环境与跨目录导入隔离层(Issue #14 评测套件的唯一 shim)。

为什么要有这个文件:
- `dify_eval_env`/`dify_eval_judge` 是无包属性的裸模块(位于 tests/dify_deepeval/),
  跨目录裸名 import 只在 conftest 注入 sys.path 之后的运行期成立——IDE/linter 静态
  解析标红,且收集顺序变化时可能失联。全部跨目录引用收敛到本文件的薄包装
  (调用时才把 dify 目录推进 sys.path,单点、显式、带溯源)。
- 同理,测试文件**不得** `import conftest`:pytest 各目录的 conftest 共用
  `sys.modules["conftest"]` 名额,绑到哪个取决于收集顺序,是顺序依赖别名。
  工具函数(repeats/run_label/RESULT_KEY 等)住这里,conftest 与测试文件都从这里取。
"""
from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_HERE = Path(__file__).resolve().parent
BACKEND_ROOT = _HERE.parents[1]
DIFY_DIR = BACKEND_ROOT / "tests" / "dify_deepeval"

ENV_LIVE = "EVAL_RUN_LIVE_JD_PARSE"
ENV_REPEATS = "JD_PARSE_REPEATS"
ENV_LABEL = "JD_PARSE_LABEL"
ENV_REPORT = "JD_PARSE_REPORT"
RESULT_KEY = "jd_parse_result"

# 镜像数据集名(与 dify_eval_env.DATASET_JD_PARSE 一致,改名要同步)
DATASET_JD_PARSE = "jd-parse"

REPORT_DIR = BACKEND_ROOT / "evals" / "reports"


def _ensure_dify_path() -> None:
    if str(DIFY_DIR) not in sys.path:
        sys.path.insert(0, str(DIFY_DIR))


# ---- dify 套件复用面(仅 import,不改动那套) ----

def truthy(value: Optional[str]) -> bool:
    _ensure_dify_path()
    from dify_eval_env import truthy as _f

    return _f(value)


def preflight_prompt_pins() -> Dict[str, str]:
    """坏钉法必须整场红(版本诚实);异常原样上抛。"""
    _ensure_dify_path()
    from dify_eval_env import preflight_prompt_pins as _f

    return _f()


# ---- 评估镜像面(Issue #20:三套件共用 dify_eval_env 单点 shim) ----

def init_eval_langfuse(**kw: Any) -> Optional[str]:
    """挂镜像会话(dataset/items/label…全 kw 透传);返回错误说明或 None,**永不抛**。"""
    _ensure_dify_path()
    from dify_eval_env import init_eval_langfuse as _f

    return _f(**kw)


def mirror_eval_traces(rows: List[Dict[str, Any]], summary: Optional[Dict[str, Any]] = None) -> Optional[str]:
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


def eval_trace_flag() -> bool:
    _ensure_dify_path()
    from dify_eval_env import eval_trace_flag as _f

    return _f()


def eval_mirror_state() -> Dict[str, Any]:
    _ensure_dify_path()
    from dify_eval_env import eval_mirror_state as _f

    return _f()


def mirror_error() -> Optional[str]:
    _ensure_dify_path()
    from dify_eval_env import mirror_error as _f

    return _f()


def print_mirror_summary(state: Optional[Dict[str, Any]], error: Optional[str] = None) -> None:
    _ensure_dify_path()
    from dify_eval_env import print_mirror_summary as _f

    return _f(state, error)


def judge_enabled() -> bool:
    _ensure_dify_path()
    from dify_eval_judge import judge_enabled as _f

    return _f()


def get_judge_model(*, reset: bool = False) -> Any:
    _ensure_dify_path()
    from dify_eval_judge import get_judge_model as _f

    return _f(reset=reset)


def rubric_to_steps(rubric: str) -> List[str]:
    _ensure_dify_path()
    from dify_eval_judge import rubric_to_steps as _f

    return _f(rubric)


# ---- 套件自身环境 ----

def live_enabled() -> bool:
    return truthy(os.getenv(ENV_LIVE) or "")


def repeats() -> int:
    return max(1, int(os.getenv(ENV_REPEATS) or "3"))


def run_label() -> str:
    return (os.getenv(ENV_LABEL) or "unlabeled").strip()


def report_override_path() -> Optional[Path]:
    raw = (os.getenv(ENV_REPORT) or "").strip()
    return Path(raw) if raw else None


def judge_active() -> bool:
    return judge_enabled()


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
