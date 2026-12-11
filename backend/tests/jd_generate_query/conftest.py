"""jd_generate_query 套件的 pytest 装配(JD 生成提示词 A/B,2026-12-07)。

职责(同 `tests/jd_parse_deepeval/conftest.py` 纪律,叠加 dify 套件的证据面):
1. 门禁——默认活体两文件全 skip(`EVAL_RUN_LIVE_JD_GENERATE=1` 才真连 Dify/裁判);
   selfcheck 与草稿文件不受门禁(静态,零网络)。
2. 钉注入预检——`PROMPT` 在场时先 init_eval_mlflow 再 preflight_prompt_pins,
   坏了整场 UsageError 红(版本诚实);仅活体无钉法时 mlflow init 失败降级为
   报告里的 mlflow_init_error,不拦评测。
3. 报告——session 结束写 `evals/reports/jd_generate_<label>_<UTC>.json`
   (可 `JD_GENERATE_REPORT` 指定路径),并在 mlflow 评估实验
   (`{MLFLOW_EXPERIMENT_NAME}-deepeval`)起一条 `jd-generate-ab-*` run:
   四线指标 log_metrics + 逐用例明细 log_table,证据与 jd_parse 留档同格。
导入纪律:跨目录引用一律走 jd_generate_env shim;测试文件不 import conftest,
release 断言取数经 `release_rows` fixture 暴露的进程内行表。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import jd_generate_env as env  # noqa: E402
from jd_generate_cases import CASES_DIR  # noqa: E402

RESULT_KEY = env.RESULT_KEY
LIVE_FILES = {"test_jd_generate_live.py", "test_jd_generate_release.py"}

_state: Dict[str, Any] = {"pins": None, "rows": {}, "mlflow_error": None}


def pytest_configure(config: pytest.Config) -> None:
    # deepeval 自带 pytest 插件会遥测/刷 skip 行,本套件用普通 pytest 入口(同 dify 套件)
    if not env.truthy(os.getenv(env.ENV_KEEP_PLUGIN) or ""):
        plugin = config.pluginmanager.get_plugin("deepeval")
        if plugin is not None:
            config.pluginmanager.unregister(plugin)

    prompt_env = (os.getenv(env.ENV_PROMPT) or "").strip()
    if not prompt_env and not env.live_enabled():
        return
    # 顺序固定先 init 后 preflight:预检的 registry 取数要关联进 -deepeval 实验(见 dify_eval_env)
    try:
        env.init_eval_mlflow()
    except Exception as exc:
        _state["mlflow_error"] = f"{type(exc).__name__}: {exc}"
        if prompt_env:
            raise pytest.UsageError(f"评估 A/B 装配失败(PROMPT 在场必须可挂实验):{_state['mlflow_error']}") from exc
    if prompt_env:
        try:
            _state["pins"] = env.preflight_prompt_pins()
        except Exception as exc:
            raise pytest.UsageError(f"PROMPT 注入预检失败: {exc}") from exc


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool:
    """豁免草稿 `test_jd_generate.py` 的收集(文件本身不改一字)。

    草稿是 README 的示意蓝图:模块级 `PromptAlignmentMetric()` 构造要求
    OPENAI_API_KEY,而本工程裁判走 Qwen 兼容端点——收集期必炸,会把整目录拖红。
    它的等价实现已落在本目录 *_selfcheck / *_live / *_release 三个文件中;
    只豁免这一个名字,新文件坏了照常红(不是吞收集错误)。
    """
    return collection_path.name == "test_jd_generate.py"


def pytest_collection_modifyitems(items) -> None:
    if env.live_enabled():
        return
    for item in items:
        if item.path.name in LIVE_FILES:
            item.add_marker(
                pytest.mark.skip(
                    reason=f"{env.ENV_LIVE}=1 才真连 Dify/裁判(JD 生成活体 A/B)"
                )
            )


@pytest.fixture(scope="session")
def release_rows() -> Dict[str, Any]:
    """活体用例逐行结果(含 skip/fail 行),供 release 门禁测试聚合。"""
    return _state["rows"]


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


# ------------------------------------------------------------------ 报告

def _cases_digest() -> Dict[str, Any]:
    files: Dict[str, str] = {}
    digest = hashlib.sha256()
    for path in sorted(CASES_DIR.glob("*.json")):
        payload = path.read_bytes()
        files[path.name] = hashlib.sha256(payload).hexdigest()[:16]
        digest.update(path.name.encode())
        digest.update(payload)
    return {"files": files, "combined_sha256": digest.hexdigest()[:16]}


def _mean(values: List[float]):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 4) if values else None


def _build_documents(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    executed = [r for r in rows if not r.get("skipped_infra") and r.get("has_outputs")]
    judged = [r for r in executed if r.get("alignment_score") is not None]
    arena = [r for r in executed if r.get("arena_winner")]
    new_wins = sum(1 for r in arena if r["arena_winner"] == "new")

    def rate(pred):
        return _mean([1.0 if pred(r) else 0.0 for r in executed]) if executed else None

    summary = {
        "executed": len(executed),
        "case_pass_rate": rate(lambda r: r.get("case_pass")),
        # 四线门禁口径(README 第三步):
        "compliance_pass_rate": rate(lambda r: r.get("new_compliance_pass")),
        "format_pass_rate": rate(lambda r: r.get("new_format_pass")),
        "avg_alignment": _mean([r.get("alignment_score") for r in judged]),
        "arena_new_win_rate": round(new_wins / len(arena), 4) if arena else None,
        # 披露线(不卡发布,进报告供人工抽检):
        "fidelity_pass_rate": rate(lambda r: r.get("new_fidelity_pass")),
        "avg_rubric": _mean([r.get("rubric_score") for r in executed]),
        "avg_compliance_judge": _mean([r.get("compliance_score") for r in executed]),
        "avg_new_rule_score": _mean([r.get("new_rule_score") for r in executed]),
        "avg_old_rule_score": _mean([r.get("old_rule_score") for r in executed]),
        "old_format_pass_rate": rate(lambda r: r.get("old_format_pass")),
        "old_compliance_pass_rate": rate(lambda r: r.get("old_compliance_pass")),
        "arena_new_wins": new_wins,
        "arena_old_wins": sum(1 for r in arena if r["arena_winner"] == "old"),
        "arena_ties": sum(1 for r in arena if r["arena_winner"] == "tie"),
        "arena_ran": len(arena),
        "skipped_infra": sum(1 for r in rows if r.get("skipped_infra")),
    }
    meta = {
        "suite": "jd_generate_query",
        "label": env.run_label(),
        "timestamp_utc": env.utc_now_iso(),
        "prompt_pins_env": os.getenv(env.ENV_PROMPT) or "",
        "resolved_pins": _state["pins"],
        "judge_enabled": env.judge_enabled() if executed else None,
        "new_source": sorted({str(r.get("new_source")) for r in rows if r.get("new_source")}),
        "new_pin": sorted({str(r.get("new_pin")) for r in rows if r.get("new_pin")}),
        "cases": _cases_digest(),
        "git_sha": env.git_sha(),
        "env": {
            env.ENV_LIVE: os.getenv(env.ENV_LIVE),
            env.ENV_NEW_FROM_REGISTRY: os.getenv(env.ENV_NEW_FROM_REGISTRY),
            env.ENV_DISABLE_JUDGE: os.getenv(env.ENV_DISABLE_JUDGE),
            "EVAL_JUDGE_MODEL": os.getenv("EVAL_JUDGE_MODEL"),
        },
        "mlflow_error": _state["mlflow_error"],
    }
    skipped = [r for r in rows if r.get("skipped_infra")]
    return {
        "_meta": meta,
        "summary": summary,
        "cases": sorted(executed, key=lambda r: r["case_id"]),
        # skip 也留现场(基础设施原因/半截分数),防 skip 风暴被洗成无痕
        "skipped_cases": sorted(skipped, key=lambda r: r["case_id"]),
    }


_TABLE_FIELDS = (
    "case_id", "category", "new_source", "has_outputs", "skipped_infra", "case_pass",
    "new_format_pass", "new_compliance_pass", "new_fidelity_pass",
    "old_format_pass", "old_compliance_pass",
    "new_rule_score", "old_rule_score", "alignment_score", "rubric_score",
    "compliance_score", "arena_winner", "new_chars", "old_chars",
    "new_latency_s", "old_latency_s",
)


def _log_mlflow(summary: Dict[str, Any], rows: List[Dict[str, Any]]) -> None:
    executed = [r for r in rows if not r.get("skipped_infra") and r.get("has_outputs")]
    if not executed:
        return
    try:
        import mlflow

        metric_names = (
            "compliance_pass_rate", "format_pass_rate", "avg_alignment",
            "arena_new_win_rate", "case_pass_rate", "fidelity_pass_rate",
            "avg_rubric", "avg_compliance_judge", "avg_new_rule_score",
            "avg_old_rule_score", "old_format_pass_rate", "old_compliance_pass_rate",
        )
        with mlflow.start_run(run_name=f"jd-generate-ab-{env.run_label()}-{env.utc_stamp()}"):
            mlflow.log_metrics({k: float(summary[k]) for k in metric_names if summary.get(k) is not None})
            mlflow.log_params({
                "suite": "jd_generate_query",
                "label": env.run_label(),
                "new_source": ",".join(summary.get("_new_source", [])),
                "judge_enabled": str(summary.get("_judge_enabled")),
            })
            table = [{k: r.get(k) for k in _TABLE_FIELDS} for r in executed]
            # 此版本 mlflow.log_table 只收 DataFrame/dict of lists(list[dict] 直接抛)
            import pandas as pd

            mlflow.log_table(data=pd.DataFrame(table), artifact_file="jd_generate_eval_details.json")
    except Exception as exc:
        _state["mlflow_error"] = f"log_mlflow: {type(exc).__name__}: {exc}"


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    try:
        err = env.flush_eval_traces()
    except Exception as exc:
        err = f"flush_eval_traces: {type(exc).__name__}: {exc}"
    if err:
        print(f"[warn] 评估 trace flush 失败(MLflow UI 可能缺条):{err}", file=sys.stderr)
    if hasattr(session.config, "workerinput"):
        return
    rows = list(_state["rows"].values())
    if not rows:
        return
    document = _build_documents(rows)
    document["_meta"]["judge_enabled"] = document["_meta"]["judge_enabled"]
    document["summary"]["_new_source"] = document["_meta"]["new_source"]
    document["summary"]["_judge_enabled"] = document["_meta"]["judge_enabled"]
    _log_mlflow(document["summary"], rows)
    document["_meta"]["mlflow_error"] = _state["mlflow_error"]
    document["summary"].pop("_new_source")
    document["summary"].pop("_judge_enabled")

    env.REPORT_DIR.mkdir(parents=True, exist_ok=True)
    default_path = env.REPORT_DIR / f"jd_generate_{document['_meta']['label']}_{env.utc_stamp()}.json"
    text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    default_path.write_text(text, encoding="utf-8")
    override = env.report_override_path()
    if override:
        override.parent.mkdir(parents=True, exist_ok=True)
        override.write_text(text, encoding="utf-8")
    s = document["summary"]
    print("\n=== JD 生成 A/B 报告 ===")
    print(f"执行 {s['executed']}｜跳过(基础设施) {s['skipped_infra']}｜"
          f"合规 {s['compliance_pass_rate']}｜格式 {s['format_pass_rate']}｜"
          f"对齐 {s['avg_alignment']}｜新版胜率 {s['arena_new_win_rate']}")
    print(f"旧版对照:格式 {s['old_format_pass_rate']}｜合规 {s['old_compliance_pass_rate']}")
    if _state["mlflow_error"]:
        print(f"[warn] mlflow:{_state['mlflow_error']}")
    print(f"[jd_generate] report -> {default_path}")
