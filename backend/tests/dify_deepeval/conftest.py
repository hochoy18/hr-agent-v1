"""Dify deepeval 套件的 pytest 装配。

职责：
1. 用例参数化——消费 `evals/dify_cases/dify_deepeval_cases.json`（由 dify_cases.json 生成），
   把 tags 归一化出的 markers 打在每条参数上，供 `-m "tier_l1 or tier_l2"` 选择门禁集。
2. Skip 阶梯——默认零网络全 skip；`EVAL_RUN_LIVE_DIFY=1` 才真连；会话级探测区分两类：
   连不上/5xx 抖动 → 整组 skip（基础设施不可用 ≠ 质量回归），配置或鉴权错误（400/401/…）→ 整组红。
   `pending_evaluator_ext` 用例带原因 skip。
3. 结果记录——每条用例的规则/裁判分数经 `user_properties` 回传，兼容 pytest-xdist
   （xdist 的 controller 收不到 items，身份字段按 `test[case_id]` 反解 + 用例集索引补齐），
   session 结束写 `evals/reports/dify_eval_<UTC>.json` + `dify_eval_latest.json`（字段名沿用旧套件，
   给 Phase 2 的 `--baseline` 回归留兼容）。
4. Prompt A/B（Issue #7）+ 评估镜像（Issue #20）——`PROMPT=name@ref` 注入在
   `pytest_configure` 预检；镜像载体换 Langfuse（`environment="evaluation"`，
   dataset=`dify-deepeval`），trace/报告双留版本证据。预检坏了整场会话 UsageError
   红（绝不静默兜底冒充钉过的版本）；镜像平台故障只进报告 `_meta.mirror_error`
   与 stderr 告警——门禁真源是本地报告，未验证绝不冒充绿灯。

不在此处做门禁判定：阈值聚合在 `scripts/eval_dify_gate.py`，pytest 只负责跑与记。
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import platform
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from dify_eval_cases import (  # noqa: E402
    DifyEvalCase,
    default_cases_path,
    default_generated_cases_path,
    load_deepeval_cases,
    source_sha256,
)
from dify_eval_env import (  # noqa: E402
    DATASET_DIFY_DEEPEVAL,
    ENV_CASES_FILE,
    ENV_CASES_SOURCE,
    ENV_DISABLE_JUDGE,
    ENV_EVAL_TRACE,
    ENV_KEEP_PLUGIN,
    ENV_LIVE,
    ENV_PROMPT,
    ENV_PROBE_TIMEOUT,
    PROBE_MISCONFIGURED,
    PROBE_OK,
    PROBE_UNREACHABLE,
    classify_status,
    eval_langfuse_active,
    eval_mirror_state,
    eval_trace_flag,
    flush_eval_traces,
    init_eval_langfuse,
    is_executed_row,
    mirror_error,
    mirror_eval_traces,
    preflight_prompt_pins,
    print_mirror_summary,
    prompt_meta_section,
    truthy,
)

BACKEND_ROOT = _HERE.parents[1]
REPORT_DIR = BACKEND_ROOT / "evals" / "reports"

_RESULT_KEY = "dify_eval_result"
_store: Dict[str, Dict[str, Any]] = {}
_by_nodeid: Dict[str, str] = {}
_case_index: Optional[Dict[str, DifyEvalCase]] = None

_truthy = truthy


def _case_index_map() -> Dict[str, DifyEvalCase]:
    """controller 侧的 case_id → 用例索引（惰性，读本地用例集，不联网）。

    xdist 下 controller 不会拿到 items（收集发生在 worker 里），`pytest_collection_modifyitems`
    在 controller 上是空跑，所以身份字段必须能从 case_id 反查，见 `_identity_fields`。
    """
    global _case_index
    if _case_index is None:
        try:
            _case_index = {case.id: case for case in _cases_for_collection()}
        except Exception:  # 用例集读坏了也不该把报告 hook 拖崩，交给自检用例去报错
            _case_index = {}
    return _case_index


def _identity_fields(case_id: str) -> Dict[str, Any]:
    case = _case_index_map().get(case_id)
    if case is None:
        return {"case_id": case_id}
    return {
        "case_id": case.id,
        "name": case.name,
        "workflow_type": case.workflow_type,
        "markers": case.markers,
    }


def _case_id_from_nodeid(nodeid: str) -> Optional[str]:
    """从 `test_dify_workflow[jd_001_xxx]` 取 case_id——参数化 id 就是 case_id。

    只认用例集里存在的 id，避免把同目录其他参数化测试（跑整个 tests/ 时）混进报告。
    """
    tail = nodeid.rsplit("[", 1)
    if len(tail) != 2 or not tail[1].endswith("]"):
        return None
    candidate = tail[1][:-1]
    return candidate if candidate in _case_index_map() else None


def _cases_for_collection() -> List[DifyEvalCase]:
    case_file = os.getenv(ENV_CASES_FILE)
    source_file = os.getenv(ENV_CASES_SOURCE)
    return load_deepeval_cases(
        Path(case_file) if case_file else None,
        source_path=Path(source_file) if source_file else None,
    )


# --------------------------------------------------------------------- 收集


def pytest_configure(config: pytest.Config) -> None:
    """关掉 deepeval 自带的 pytest 插件（本套件用普通 pytest 入口，不需要它的
    遥测/tracing/sessionfinish 打印，它还会给每条 skip 刷一行）。
    需要保留时设 `DIFY_EVAL_KEEP_DEEPEVAL_PLUGIN=1`，或始终用 `-p no:deepeval`。"""
    if not _truthy(os.getenv(ENV_KEEP_PLUGIN)):
        plugin = config.pluginmanager.get_plugin("deepeval")
        if plugin is not None:
            config.pluginmanager.unregister(plugin)
    setup_prompt_ab(config)


def _mirror_items() -> List[Dict[str, Any]]:
    """dataset items = 本地用例集的 golden 镜像(AC2):input=query+inputs,
    expected_output=规则断言四件套,metadata=身份/tags/markers。读盘失败退空集
    (init 会以 "dataset items 初建全部失败/无条目" 软暴露,不拦评测)。"""
    try:
        cases = _cases_for_collection()
    except Exception:
        return []
    return [
        {
            "id": case.id,
            "input": {"query": case.query, "inputs": case.inputs},
            "expected_output": {
                "expected_keywords": case.expected_keywords,
                "required_sections": case.required_sections,
                "forbidden_keywords": case.forbidden_keywords,
                "min_length": case.min_length,
            },
            "metadata": {
                "name": case.name,
                "workflow_type": case.workflow_type,
                "tags": case.tags,
                "markers": case.markers,
            },
        }
        for case in cases
    ]


def setup_prompt_ab(config: pytest.Config) -> None:
    """T6 注入预检 + #20 评估镜像装配:活体跑(`EVAL_RUN_LIVE_DIFY=1`)、`PROMPT=…`
    (钉版本)或 `EVAL_LANGFUSE_TRACE=1`(旧名 `EVAL_MLFLOW_TRACE` 仍兼容)任一在场,
    即预检注入并挂上 Langfuse 镜像会话——"每次 run 都镜像"(AC1),与 jd 两套同口径。

    红线一分为二(#20 换轨纪律):
    - 预检**仍然硬红**:注入畸形、名字未登记、钉的版本不可达——pytest.UsageError
      整场红,绝不静默兜底冒充钉过的版本(预检真实解析一次 registry,版本证据进
      报告 _meta.prompt.resolved_versions);
    - 镜像 init **软**:平台失联/鉴权失败只 stderr 告警并进 mirror_error——评测与
      门禁不拦(本地报告是真源,AC4)。旧顺序"先 init 后 preflight"是为 mlflow
      实验关联服务的,Langfuse 预检独立,已改为先 preflight。
    xdist:dataset items 只由 controller 写;worker 走 attach_only 会话挂名,让本
    进程能起 live 用例 span。注意降级事实:worker span 的 eval_run 标签是各进程
    自定 run 名(平台无对应 run),mirror 侧 live_trace_id 只在单进程跑法下完整,
    并行模式下跨引缺位——对账一律以 controller 的 run 为准,不粉饰。
    """
    if (
        not (os.getenv(ENV_PROMPT) or "").strip()
        and not eval_trace_flag()
        and not truthy(os.getenv(ENV_LIVE) or "")
    ):
        return
    try:
        preflight_prompt_pins()
    except Exception as exc:
        raise pytest.UsageError(
            f"评估 A/B 预检失败（{ENV_PROMPT}/{ENV_EVAL_TRACE}）：{type(exc).__name__}: {exc}"
        ) from exc
    err = init_eval_langfuse(
        dataset=DATASET_DIFY_DEEPEVAL,
        items=[] if hasattr(config, "workerinput") else _mirror_items(),
        attach_only=hasattr(config, "workerinput"),
    )
    if err:
        print(f"[warn] 评估镜像未激活(不影响评测与门禁):{err}", file=sys.stderr)


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "dify_case" not in metafunc.fixturenames:
        return
    params = [
        pytest.param(case, id=case.id, marks=[getattr(pytest.mark, m) for m in case.markers])
        for case in _cases_for_collection()
    ]
    metafunc.parametrize("dify_case", params)


def _register(case_id: str, nodeid: str) -> Dict[str, Any]:
    _by_nodeid.setdefault(nodeid, case_id)
    row = _store.setdefault(
        case_id, dict(_identity_fields(case_id), outcome="not-run", failure_reasons=[])
    )
    row.setdefault("nodeid", nodeid)
    return row


def pytest_collection_modifyitems(
    session: pytest.Session, config: pytest.Config, items: List[pytest.Item]
) -> None:
    """登记所有被收集的用例，保证「连 skip 都没走到」的用例也进报告（门禁靠它兜 skip 风暴）。

    只在收集发生的那个进程里有效；xdist 的 controller 走 `pytest_xdist_node_collection_finished`。
    """
    for item in items:
        callspec = getattr(item, "callspec", None)
        case = callspec.params.get("dify_case") if callspec else None
        if isinstance(case, DifyEvalCase):
            _register(case.id, item.nodeid)


if importlib.util.find_spec("xdist") is not None:
    # 条件定义：pytest 会拒绝插件/conftest 里不认识的 pytest_* 钩子名，
    # 而 `pytest_xdist_node_collection_finished` 只有装了 pytest-xdist 才存在。
    def pytest_xdist_node_collection_finished(node, ids: List[str]) -> None:
        """xdist：controller 收不到 items（收集在 worker 里），改从各 worker 回报的 nodeid 登记。"""
        for nodeid in ids:
            case_id = _case_id_from_nodeid(nodeid)
            if case_id:
                _register(case_id, nodeid)


# ------------------------------------------------------------------ fixtures


@pytest.fixture(scope="session")
def dify_live_ready() -> bool:
    """opt-in + 连通性探测。

    不可达 → 整组 skip（基础设施抖动不算质量回归）；
    配置/鉴权错误 → 整组 fail（CI 里漏配 key 必须红，不能被 skip 洗成绿）。
    """
    if not _truthy(os.getenv(ENV_LIVE)):
        pytest.skip(f"未设置 {ENV_LIVE}=1，跳过真实 Dify 调用（普通回归不该联网）")
    kind, detail = _probe_dify()
    if kind == PROBE_MISCONFIGURED:
        pytest.fail(f"Dify 配置/鉴权错误（不是抖动，必须修环境）：{detail}")
    if kind != PROBE_OK:
        pytest.skip(f"Dify 服务不可达，跳过整组：{detail}")
    return True


@pytest.fixture
def dify_result(request: pytest.FixtureRequest):
    """测试体内往这里塞数据，teardown 时经 user_properties 交给报告（xdist 友好）。"""
    state: Dict[str, Any] = {}
    yield state
    _merge_recorded_scores(state)
    # 只带分数/原因；outcome 由 pytest_runtest_logreport 从各阶段 report 推导（teardown 才回传）
    request.node.user_properties.append((_RESULT_KEY, dict(state)))


def _merge_recorded_scores(state: Dict[str, Any]) -> None:
    """把指标登记的分数并进结果行（登记表在跑测试的那个进程里，所以必须在 worker 内取）。

    展开与去重口径在 `dify_eval_records.collect`，那里有离线单测。
    """
    from dify_eval_records import collect

    state.update(collect(state.get("case_id")))


def _probe_dify() -> Tuple[str, str]:
    """返回 `(PROBE_* 分类, 说明)`——分类口径与单条调用共用 `classify_status`。"""
    from app.core.config import settings

    base = (settings.DIFY_BASE_URL or "").rstrip("/")
    if not base or not settings.DIFY_API_KEY:
        return PROBE_MISCONFIGURED, "DIFY_BASE_URL / DIFY_API_KEY 未配置"
    try:
        import httpx

        timeout = float(os.getenv(ENV_PROBE_TIMEOUT, "10"))
        response = httpx.get(
            f"{base}/parameters",
            headers={"Authorization": f"Bearer {settings.DIFY_API_KEY}"},
            timeout=timeout,
        )
    except Exception as exc:
        return PROBE_UNREACHABLE, f"{type(exc).__name__}: {exc}"
    kind = classify_status(response.status_code)
    if kind == PROBE_OK:
        return PROBE_OK, "ok"
    detail = f"HTTP {response.status_code}"
    if kind == PROBE_MISCONFIGURED:
        detail = f"{detail} - {response.text[:160]}"
    return kind, detail


# ---------------------------------------------------------------- 结果聚合


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """outcome 从各阶段 report 推导，分数从 teardown 回传的 user_properties 里取。

    不能只看 call 阶段：`dify_result` 是在 fixture teardown 才挂到 user_properties 上的，
    那时 call report 已经发完了。
    """
    payload = next(
        (value for key, value in (getattr(report, "user_properties", None) or []) if key == _RESULT_KEY),
        None,
    )
    case_id = (
        _by_nodeid.get(report.nodeid)
        or _case_id_from_nodeid(report.nodeid)  # xdist：controller 没有 items，只能按参数化 id 认
        or (payload or {}).get("case_id")
    )
    if case_id is None:
        return
    row = _store.setdefault(
        case_id, dict(_identity_fields(case_id), outcome="not-run", failure_reasons=[])
    )
    if payload is not None:
        row.update({k: v for k, v in payload.items() if k != "outcome" and v not in (None, [], {})})

    if report.when == "setup":
        if report.skipped:
            row["outcome"] = "skipped"
            row["skip_reason"] = _skip_reason(report)
        elif report.failed:
            # setup 失败几乎都是 fixture 判定（配置/鉴权错误），取 E 行才有信息量
            row["outcome"] = "error"
            row.setdefault("failure_reasons", []).append(f"setup 失败：{_short_assertion(report)}")
    elif report.when == "call":
        if report.passed:
            row["outcome"] = "passed"
        elif report.skipped:
            # 用例体内的 pytest.skip（如 pending_evaluator_ext）落在这里，不在 setup 阶段
            row["outcome"] = "skipped"
            row["skip_reason"] = row.get("skip_reason") or _skip_reason(report)
        else:
            row["outcome"] = "failed"
        row["duration_seconds"] = round(report.duration, 3)
        if report.failed and not row.get("failure_reasons"):
            row["failure_reasons"] = [_short_assertion(report)]


def _short_assertion(report: pytest.TestReport) -> str:
    text = str(getattr(report, "longrepr", "") or "").strip()
    for line in reversed(text.splitlines()):
        if line.strip().startswith("E "):
            return line.strip()[1:].strip()[:500]
    return text[-500:].strip() or "断言失败（详见 junit）"


_LOCATION_LINE = re.compile(r"^(\S+\.py):\d+:\s+\w+$")


def _skip_reason(report: pytest.TestReport) -> str:
    """取 `pytest.skip("原因")` 的文本（xdist 传回来的 longrepr 形态不稳定，逐层兜底）。

    末尾常是 `path/to/file.py:123: Skipped` 这类定位行，没有信息量，跳过它取上一条。
    """
    text = getattr(report, "longreprtext", "") or str(getattr(report, "longrepr", "") or "")
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped or _LOCATION_LINE.match(stripped):
            continue
        return stripped[:400]
    return "skipped（未记录原因）"


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if hasattr(session.config, "workerinput"):
        # xdist worker：不写报告不镜像（镜像 controller 单点），但要 flush 自己的 live span
        err = flush_eval_traces()
        if err:
            print(f"[warn] 评估 trace flush 失败（Langfuse UI 可能缺条）：{err}", file=sys.stderr)
        return
    if not _store:
        return
    for row in _store.values():
        row.pop("nodeid", None)
    document = build_report_document(dict(_store), exitstatus=int(exitstatus))
    executed = document["executed_cases"]
    # 镜像顺序：先 mirror 后 flush，报告里的 mirror_error 才是到 session 末的完整现场
    #（未验证绝不冒充绿灯）。只镜像执行过的行——skip/not-run 不制造空 trace 噪音。
    mirrored_rows = [r for r in document["case_results"] if is_executed_row(r)]
    mirror = mirror_eval_traces(mirrored_rows, document) if mirrored_rows else None
    if mirror:
        print(f"[warn] 评估镜像不完整(门禁不受影响,本地报告为真源):{mirror}", file=sys.stderr)
    err = flush_eval_traces()
    if err:
        print(f"[warn] 评估 trace flush 失败（Langfuse UI 可能缺条）：{err}", file=sys.stderr)
    if eval_langfuse_active() or mirror_error():
        document["_meta"]["langfuse_mirror"] = eval_mirror_state()
        document["_meta"]["mirror_error"] = mirror_error()
    force = truthy(os.getenv("DIFY_EVAL_FORCE_REPORT"))
    paths: List[Path] = []
    if executed or force:
        paths = write_report(document)
    _print_summary(document, paths, wrote=bool(paths))


# ------------------------------------------------------------------ 报告


def build_report_document(
    rows: Dict[str, Dict[str, Any]], *, exitstatus: int = 0
) -> Dict[str, Any]:
    results = sorted(rows.values(), key=lambda r: str(r.get("case_id")))
    executed = [r for r in results if is_executed_row(r)]
    passed = [r for r in executed if r.get("outcome") == "passed"]
    failed = [r for r in executed if r.get("outcome") != "passed"]
    rule_scores = [
        score
        for r in results
        for score in (r.get("rule_scores") or {}).values()
        if isinstance(score, (int, float))
    ]
    judge_scores = [
        r["judge_score"] for r in results if isinstance(r.get("judge_score"), (int, float))
    ]
    now = dt.datetime.now(dt.timezone.utc)
    latencies = [
        (r.get("dify") or {}).get("latency_seconds") or r.get("duration_seconds")
        for r in results
    ]
    latencies = [float(v) * 1000 for v in latencies if isinstance(v, (int, float))]
    return {
        "_meta": _report_meta(now),
        # 旧套件字段名保持兼容（Phase 2 的 --baseline 回归读这些）
        "run_id": str(uuid.uuid4()),
        "generated_at": now.isoformat(timespec="milliseconds"),
        "repeat_runs": 1,
        "average_latency_ms": round(sum(latencies) / len(latencies)) if latencies else None,
        "total_cases": len(results),
        "executed_cases": len(executed),
        "passed_cases": len(passed),
        "failed_cases": len(failed),
        "skipped_cases": len(results) - len(executed),
        "pass_rate": round(len(passed) / len(executed), 4) if executed else None,
        "average_rule_score": round(sum(rule_scores) / len(rule_scores), 4) if rule_scores else None,
        "average_judge_score": round(sum(judge_scores) / len(judge_scores), 4)
        if judge_scores
        else None,
        "judge_enabled": judge_enabled_report(),
        "exitstatus": exitstatus,
        "case_results": results,
    }


def judge_enabled_report() -> bool:
    from dify_eval_judge import judge_enabled

    return judge_enabled()


def _report_meta(generated_at: Optional[dt.datetime] = None) -> Dict[str, Any]:
    generated = default_generated_cases_path()
    source = default_cases_path()
    document: Dict[str, Any] = {
        "generated_at_utc": (generated_at or dt.datetime.now(dt.timezone.utc)).isoformat(
            timespec="seconds"
        ),
        "case_set_file": generated.relative_to(BACKEND_ROOT).as_posix(),
        "case_set_source": source.relative_to(BACKEND_ROOT).as_posix(),
        "case_set_source_sha256": _safe_sha256(source),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "pytest": _pytest_version(),
        "git": _git_sha(),
        "env": {
            ENV_LIVE: os.getenv(ENV_LIVE),
            ENV_DISABLE_JUDGE: os.getenv(ENV_DISABLE_JUDGE),
            "EVAL_JUDGE_MODEL": os.getenv("EVAL_JUDGE_MODEL"),
            "EVAL_GEVAL_STEPS": os.getenv("EVAL_GEVAL_STEPS"),
            ENV_PROMPT: os.getenv(ENV_PROMPT),
        },
        # A/B 版本证据(T6):两轮报告的 injection/resolved_versions 不同、分数可比对
        "prompt": prompt_meta_section(),
    }
    if generated.exists():
        try:
            meta = json.loads(generated.read_text(encoding="utf-8")).get("_meta") or {}
            document["case_set_generated_by"] = meta.get("generated_by")
        except Exception:
            pass
    return document


def _safe_sha256(path: Path) -> Optional[str]:
    try:
        return source_sha256(path)
    except OSError:
        return None


def _pytest_version() -> str:
    try:
        import pytest as _pytest

        return _pytest.__version__
    except Exception:
        return "unknown"


def _git_sha() -> Optional[str]:
    try:
        return (
            subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=str(BACKEND_ROOT),
                capture_output=True,
                text=True,
                timeout=5,
            )
            .stdout.strip()
            or None
        )
    except Exception:
        return None


def write_report(document: Dict[str, Any]) -> List[Path]:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")  # 沿用旧套件命名
    paths = [REPORT_DIR / f"dify_eval_{stamp}.json", REPORT_DIR / "dify_eval_latest.json"]
    text = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    for path in paths:
        path.write_text(text, encoding="utf-8")
    return paths


def _print_summary(document: Dict[str, Any], paths: List[Path], *, wrote: bool = True) -> None:
    print("\n=== Dify deepeval 报告 ===")
    print(
        "用例 {total}｜执行 {exec_}｜通过 {passed}｜失败 {failed}｜跳过 {skipped}｜通过率 {rate}".format(
            total=document["total_cases"],
            exec_=document["executed_cases"],
            passed=document["passed_cases"],
            failed=document["failed_cases"],
            skipped=document["skipped_cases"],
            rate="-" if document["pass_rate"] is None else f"{document['pass_rate']:.1%}",
        )
    )
    print(
        f"规则均分 {document['average_rule_score'] or '-'}｜裁判均分 "
        f"{document['average_judge_score'] or '-'}（裁判 {'开' if document['judge_enabled'] else '关'}）"
    )
    if wrote:
        print("报告：" + "、".join(str(p.relative_to(BACKEND_ROOT)) for p in paths))
    else:
        print("无执行用例（全部 skip），未写报告文件；需要强制落盘设 DIFY_EVAL_FORCE_REPORT=1")
    print_mirror_summary(
        eval_mirror_state() if eval_langfuse_active() else None, mirror_error()
    )
