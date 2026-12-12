"""jd_parse_deepeval 套件的 pytest 装配(Issue #14)。

职责:
1. 门禁——默认全 skip(EVAL_RUN_LIVE_JD_PARSE=1 才真连 LLM/裁判);
   selfcheck 文件不受门禁(静态验证用例集与规则引擎,零网络)。
2. 钉注入预检——经 jd_parse_env 复用 dify 套件的 preflight:PROMPT 配置坏了整场
   UsageError 红,绝不拿兜底常量冒充钉过的版本(版本诚实原则)。
3. 报告——session 结束写 evals/reports/jd_parse_<label>_<UTC>.json,
   另可用 JD_PARSE_REPORT 指定路径(A/B 门禁脚本按此比对)。
导入纪律:跨目录引用(dify_eval_*)一律走 jd_parse_env shim,本文件与测试文件
只 import 同目录模块;不 import conftest(sys.modules 名额跨目录共享,顺序依赖)。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import jd_parse_env as env  # noqa: E402
from jd_parse_cases import DEFAULT_CASES_PATH, load_cases  # noqa: E402

RESULT_KEY = env.RESULT_KEY

_state: Dict[str, Any] = {"pins": None, "rows": {}}


def _mirror_items() -> list:
    """dataset items = 用例集 golden 镜像(AC2):input=原文,expected_output=断言
    三件套,metadata=身份/tags。读盘坏 → 空集,由 init 软暴露。"""
    try:
        cases = load_cases()
    except Exception:
        return []
    return [
        {
            "id": c.id,
            "input": c.message,
            "expected_output": {
                "expected": c.expected,
                "missing": c.missing,
                "absent_text": c.absent_text,
            },
            "metadata": {"name": c.name, "tags": list(c.tags), "source": c.source},
        }
        for c in cases
    ]


def pytest_configure(config: pytest.Config) -> None:
    prompt_env = (os.getenv("PROMPT") or "").strip()
    if prompt_env:
        # 坏 pin 直接抛 EvalSetupError → 整场 UsageError,不静默回退(版本诚实红线)
        _state["pins"] = env.preflight_prompt_pins()
    # 镜像(Issue #20):controller 单点;平台故障只告警不拦门禁;
    # 活体/PROMPT/显式 trace 开关任一在场即挂会话("每次 run 都镜像",与 dify 同口径)
    if not prompt_env and not env.live_enabled() and not env.eval_trace_flag():
        return
    if hasattr(config, "workerinput"):
        return
    err = env.init_eval_langfuse(
        dataset=env.DATASET_JD_PARSE, items=_mirror_items(), label=env.run_label()
    )
    if err:
        print(f"[warn] 评估镜像未激活(不影响评测与门禁):{err}", file=sys.stderr)


def pytest_collection_modifyitems(items) -> None:
    if env.live_enabled():
        return
    live_tests = [i for i in items if i.path.name == "test_jd_parse.py"]
    for item in live_tests:
        item.add_marker(
            pytest.mark.skip(reason=f"{env.ENV_LIVE}=1 才真连 LLM/裁判(Issue #14 活体套件)")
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
    raw_lens = [r["raw_len_avg"] for r in executed if r.get("raw_len_avg") is not None]
    llm_ms = [r["llm_ms_avg"] for r in executed if r.get("llm_ms_avg") is not None]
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
        "format_violation_case_count": sum(1 for r in executed if r.get("format_violations")),
        # 啰嗦哨兵(P2):门禁软线比对用;旧报告缺键时门禁自动跳过该线
        "avg_raw_len": round(sum(raw_lens) / len(raw_lens), 1) if raw_lens else None,
        "avg_llm_ms": round(sum(llm_ms) / len(llm_ms), 1) if llm_ms else None,
    }
    report = {
        "_meta": {
            "suite": "jd_parse_deepeval",
            "label": env.run_label(),
            "timestamp_utc": env.utc_now_iso(),
            "repeats": env.repeats(),
            "prompt_pins_env": os.getenv("PROMPT") or "",
            "resolved_pins": _state["pins"],
            "judge_enabled": env.judge_active(),
            "cases_file": str(DEFAULT_CASES_PATH.relative_to(env.BACKEND_ROOT)),
            "cases_sha256": hashlib.sha256(DEFAULT_CASES_PATH.read_bytes()).hexdigest()[:16],
            "git_sha": env.git_sha(),
        },
        "summary": summary,
        "cases": sorted(executed, key=lambda r: r["case_id"]),
    }
    # 镜像顺序:先 mirror 后 flush,报告 mirror_error 覆盖到 session 末(AC4 不冒充绿灯)
    mirror = env.mirror_eval_traces(report["cases"], summary)
    if mirror:
        print(f"[warn] 评估镜像不完整(门禁不受影响,本地报告为真源):{mirror}", file=sys.stderr)
    flush_err = env.flush_eval_traces()
    if flush_err:
        print(f"[warn] 评估 trace flush 失败(Langfuse UI 可能缺条):{flush_err}", file=sys.stderr)
    report["_meta"]["mirror_error"] = env.mirror_error()
    st = env.eval_mirror_state() if env.eval_langfuse_active() else None
    if st:
        report["_meta"]["langfuse_mirror"] = st
    env.print_mirror_summary(st, env.mirror_error())
    env.REPORT_DIR.mkdir(parents=True, exist_ok=True)
    default_path = env.REPORT_DIR / f"jd_parse_{report['_meta']['label']}_{env.utc_stamp()}.json"
    default_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    override = env.report_override_path()
    if override:
        override.parent.mkdir(parents=True, exist_ok=True)
        override.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[jd_parse] report -> {default_path}")
