"""jd_parse_deepeval 套件的 pytest 装配(Issue #14)。

职责:
1. 门禁——默认全 skip(EVAL_RUN_LIVE_JD_PARSE=1 才真连 LLM/裁判);
   selfcheck 文件不受门禁(静态验证用例集与规则引擎,零网络)。
2. 钉注入预检——复用 dify 套件的 preflight:PROMPT 配置坏了整场 UsageError 红,
   绝不拿兜底常量冒充钉过的版本(版本诚实原则)。
3. 报告——session 结束写 evals/reports/jd_parse_<label>_<UTC>.json,
   另可用 JD_PARSE_REPORT 指定路径(A/B 门禁脚本按此比对)。
4. 复用 dify_deepeval 的裁判机制(get_judge_model/rubric_to_steps),仅 import 不改动那套。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

_HERE = Path(__file__).resolve().parent
_BACKEND = _HERE.parents[1]
for _p in (_HERE, _BACKEND / "tests" / "dify_deepeval"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from dify_eval_env import preflight_prompt_pins, truthy  # noqa: E402
from dify_eval_judge import judge_enabled  # noqa: E402
from jd_parse_cases import DEFAULT_CASES_PATH  # noqa: E402

ENV_LIVE = "EVAL_RUN_LIVE_JD_PARSE"
ENV_REPEATS = "JD_PARSE_REPEATS"
ENV_LABEL = "JD_PARSE_LABEL"
ENV_REPORT = "JD_PARSE_REPORT"
RESULT_KEY = "jd_parse_result"

REPORT_DIR = _BACKEND / "evals" / "reports"

_state: Dict[str, Any] = {"pins": None, "rows": {}}


def repeats() -> int:
    return max(1, int(os.getenv(ENV_REPEATS) or "3"))


def run_label() -> str:
    return (os.getenv(ENV_LABEL) or "unlabeled").strip()


def judge_active() -> bool:
    return judge_enabled()


def pytest_configure(config: pytest.Config) -> None:
    prompt_env = (os.getenv("PROMPT") or "").strip()
    if prompt_env:
        # 坏 pin 直接抛 EvalSetupError → 整场 UsageError,不静默回退
        _state["pins"] = preflight_prompt_pins()


def pytest_collection_modifyitems(items) -> None:
    if truthy(os.getenv(ENV_LIVE) or ""):
        return
    live_tests = [i for i in items if i.path.name == "test_jd_parse.py"]
    for item in live_tests:
        item.add_marker(
            pytest.mark.skip(reason=f"{ENV_LIVE}=1 才真连 LLM/裁判(Issue #14 活体套件)")
        )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.when != "call":
        return
    for name, value in getattr(report, "user_properties", []):
        if name == RESULT_KEY:
            row = json.loads(value)
            _state["rows"][row["case_id"]] = row


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    rows = list(_state["rows"].values())
    if not rows:
        return
    executed = [r for r in rows if not r.get("skipped_infra")]
    passed = [r for r in executed if r.get("case_pass")]
    fallback_cases = [r for r in executed if r.get("fallback_hits")]
    judge_scores = [s for r in executed for s in r.get("judge_scores", []) if s is not None]
    summary = {
        "executed": len(executed),
        "passed": len(passed),
        "pass_rate": round(len(passed) / len(executed), 4) if executed else None,
        "avg_rule_score": round(
            sum(r.get("rule_score", 0.0) for r in executed) / len(executed), 4
        )
        if executed
        else None,
        "avg_judge_score": round(sum(judge_scores) / len(judge_scores), 4) if judge_scores else None,
        "fallback_case_count": len(fallback_cases),
        "fallback_total_hits": sum(r.get("fallback_hits", 0) for r in executed),
    }
    report = {
        "_meta": {
            "suite": "jd_parse_deepeval",
            "label": run_label(),
            "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "repeats": repeats(),
            "prompt_pins_env": os.getenv("PROMPT") or "",
            "resolved_pins": _state["pins"],
            "judge_enabled": judge_active(),
            "cases_file": str(DEFAULT_CASES_PATH.relative_to(_BACKEND)),
            "cases_sha256": hashlib.sha256(DEFAULT_CASES_PATH.read_bytes()).hexdigest()[:16],
            "git_sha": _git_sha(),
        },
        "summary": summary,
        "cases": sorted(executed, key=lambda r: r["case_id"]),
    }
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
    default_path = REPORT_DIR / f"jd_parse_{report['_meta']['label']}_{stamp}.json"
    default_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    env_path = os.getenv(ENV_REPORT)
    if env_path:
        Path(env_path).parent.mkdir(parents=True, exist_ok=True)
        Path(env_path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[jd_parse] report -> {default_path}")


def _git_sha() -> Optional[str]:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=_BACKEND,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip() or None
    except Exception:
        return None
