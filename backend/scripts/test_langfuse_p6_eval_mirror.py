#!/usr/bin/env python3
"""Issue #20 评估镜像活体演练(门 5):全量三套件跑分 + 本地报告↔Langfuse 镜像逐指标对账。

    .venv/bin/python scripts/test_langfuse_p6_eval_mirror.py

前置:`.env` 里 LANGFUSE_* 齐全(us.cloud 活体可用)、Dify/裁判端点可达。
子集开关:`P6_SUITES=dify,jd_generate,jd_parse`(逗号选择,默认全跑);
`P6_READBACK_TIMEOUT=240` 读回轮询秒数。

对什么账(AC2/AC3/AC5):
  1. 每个套件子进程真跑活体全量(conftest 自己 init+mirror+flush,本脚本只读结果);
  2. 本地报告 `_meta.langfuse_mirror` 给出的 run/dataset/experiment 在平台可查
     (`api.experiments.list` 按 run 名);
  3. **逐指标一致**:本地执行行的每个应镜像分数(取 shim `_row_score_values` 同一
     事实源)在平台 item trace 上按名同值存在(含 arena_winner CATEGORICAL);
     summary 指标按 `_SUMMARY_SCORES` 名单挂到 run 级分;
  4. 旧版 A/B 数据(jd-generate 的 old_* 字段)在镜像 trace metadata 里可读回;
  5. 全程 environment=evaluation;报告 `_meta.mirror_error` 必须为空——非空即红。

纪律(p2–p5 同款):未验证绝不冒充绿灯——平台失联、run 查不到、分数缺任何一项都
记 FAIL;finally 把演练新增的时间戳报告移入 `evals/reports/p6_mirror_keep/` 留作
事后对账证据(AC5 要求本地 JSON 可复查),只还原 dify_eval_latest.json 的工作树
改动;datasets 本体是长期资产(幂等 upsert)不动。

传输注记:子进程统一带 `GATEWAY_BASE_URL=""`——开发机上 MLflow 网关口 5000 被
macOS AirPlay Receiver 占用(403),按 .env 注释走 LLM_* 直连回退;这只影响 chat
链路,与被测的镜像面(Langfuse)无关。
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(BACKEND_ROOT / "tests" / "dify_deepeval"))

for _k in ("PROMPT", "EVAL_LANGFUSE_TRACE", "EVAL_MLFLOW_TRACE"):
    os.environ.pop(_k, None)  # 演练自己管注入,不被外层 shell 污染

FAILURES: List[str] = []
REPORT_DIR = BACKEND_ROOT / "evals" / "reports"
KEEP_DIR = REPORT_DIR / "p6_mirror_keep"  # 演练后本地对账证据(不入库)
READBACK_TIMEOUT = float(os.getenv("P6_READBACK_TIMEOUT", "240"))
# 网关口 5000 被 macOS AirPlay Receiver 占用(403):演练子进程统一走 .env 记录的
# "注释 GATEWAY_BASE_URL 回退直连"路径,与镜像面无关(见模块 docstring 传输注记)
DIRECT_CHAT = {"GATEWAY_BASE_URL": ""}


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def obj(value: Any) -> Dict[str, Any]:
    """REST 可能回 pydantic 模型、dict 或 JSON 字符串——统一成 dict。"""
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {"_value": parsed}
        except (json.JSONDecodeError, ValueError):
            return {"_raw": value}
    return {"_value": value}


def pytest_run(args: List[str], env_extra: Dict[str, str], timeout: float) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update(DIRECT_CHAT)  # 套件 env_extra 若显式要网关可再盖回
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "pytest", *args],
        cwd=BACKEND_ROOT, capture_output=True, text=True, timeout=timeout, env=env,
    )


def tracked_reports() -> set:
    # 宽松匹配 label 命名的时间戳报告(jd_parse_p6_2026….json);latest 系文件恒存在,
    # 不进 before/after 差集,不会被移动
    return set(
        glob.glob(str(REPORT_DIR / "dify_eval_*.json"))
        + glob.glob(str(REPORT_DIR / "jd_generate_*.json"))
        + glob.glob(str(REPORT_DIR / "jd_parse_*.json"))
    ) - {str(REPORT_DIR / "dify_eval_latest.json")}


# ------------------------------------------------------------------ 跑分

SUITES: Dict[str, Any] = {
    "dify": {
        "dataset": "dify-deepeval",
        "args": ["tests/dify_deepeval", "-q"],
        "env": {"EVAL_RUN_LIVE_DIFY": "1", "EVAL_LANGFUSE_TRACE": "1"},
        "timeout": 3000.0,
        "override": None,
    },
    "jd_generate": {
        "dataset": "jd-generate-query",
        "args": ["tests/jd_generate_query", "-q"],
        "env": {"EVAL_RUN_LIVE_JD_GENERATE": "1", "JD_GENERATE_LABEL": "p6"},
        "timeout": 1800.0,
        "override": "JD_GENERATE_REPORT",
    },
    "jd_parse": {
        "dataset": "jd-parse",
        "args": ["tests/jd_parse_deepeval", "-q"],
        "env": {"EVAL_RUN_LIVE_JD_PARSE": "1", "JD_PARSE_LABEL": "p6"},
        "timeout": 1800.0,
        "override": "JD_PARSE_REPORT",
    },
}


def run_suite(key: str, tmpdir: Path) -> Tuple[Optional[Dict[str, Any]], str]:
    """跑一个套件子进程并读回它的本地报告;返回 (报告 dict, 说明)。"""
    spec = SUITES[key]
    before = tracked_reports()
    override_path = tmpdir / f"{key}_report.json"
    env_extra = dict(spec["env"])
    if spec["override"]:
        env_extra[spec["override"]] = str(override_path)
    r = pytest_run(spec["args"], env_extra, spec["timeout"])
    tail = (r.stdout or "")[-1200:] + (r.stderr or "")[-400:]
    if override_path.exists():
        return json.loads(override_path.read_text(encoding="utf-8")), f"exit={r.returncode}"
    fresh = sorted(tracked_reports() - before)
    if fresh:
        return json.loads(Path(fresh[-1]).read_text(encoding="utf-8")), f"exit={r.returncode} 新增={fresh}"
    return None, f"exit={r.returncode};无报告产出。尾部输出:{tail}"


# ------------------------------------------------------------------ 读回

def _exc_brief(exc: BaseException) -> str:
    """APIError 的消息把 headers 放前面、body 放末尾——[:N] 截断恰好丢 body,
    这里优先取结构化字段,退而求其次取消息尾段。"""
    body = getattr(exc, "body", None)
    status = getattr(exc, "status_code", None)
    if body:
        return f"{type(exc).__name__} status={status} body={str(body)[:220]}"
    text = str(exc)
    return f"{type(exc).__name__}: …{text[-220:]}" if len(text) > 220 else f"{type(exc).__name__}: {text}"


def _find_run_page(client, run_name: str, started_at: dt.datetime, *, use_name: bool) -> Optional[Dict[str, Any]]:
    """一页 experiments.list 里找 run;use_name=False 时不带 name 参数(服务端
    若不支持该过滤,退化为窗口内分页拉取 + 客户端比对)。找到 None 也返回 None。"""
    cursor = None
    while True:
        kwargs: Dict[str, Any] = {
            "from_start_time": started_at - dt.timedelta(hours=1),
            "limit": 5 if use_name else 50,
            "score_limit": 50,  # 服务端上限 50(>50 → 400 too_big,2026-12-11 活体实测)
        }
        if use_name:
            kwargs["name"] = run_name
        if cursor:
            kwargs["cursor"] = cursor
        res = client.api.experiments.list(**kwargs)
        for e in (res.data or []):
            d = obj(e)
            if d.get("name") == run_name:
                return d
        if use_name:
            return None
        meta = obj(res.meta)
        cursor = meta.get("next_cursor") or meta.get("cursor")
        if not cursor:
            return None


def wait_for_run(client, run_name: str, started_at: dt.datetime) -> Optional[Dict[str, Any]]:
    deadline = time.time() + READBACK_TIMEOUT
    use_name = True
    name_errors = 0
    while time.time() < deadline:
        try:
            found = _find_run_page(client, run_name, started_at, use_name=use_name)
            if found is not None:
                return found
            name_errors = 0
        except Exception as exc:
            name_errors += 1
            if use_name and name_errors >= 3:
                print(f"    experiments.list(name=) 连续失败,退化为窗口分页+客户端过滤:{_exc_brief(exc)}")
                use_name = False
            else:
                print(f"    experiments.list 异常(重试):{_exc_brief(exc)}")
        time.sleep(5)
    return None


def fetch_items(client, experiment_id: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    cursor = None
    deadline = time.time() + READBACK_TIMEOUT
    while True:
        try:
            res = client.api.experiments.list_items(
                from_start_time=dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=6),
                experiment_id=experiment_id,
                # 合法 fields(core/dataset/io/metadata/itemMetadata/experimentMetadata/scores);
                # 缺 scores 会让 .6 全部误报"平台缺分"(2026-12-11 活体实测 400 invalid_value)
                fields="core,io,metadata,itemMetadata,experimentMetadata,scores",
                limit=50,
                score_limit=50,  # 同上,服务端 50 上限
                cursor=cursor,
            )
        except Exception as exc:
            print(f"    list_items 异常(重试):{_exc_brief(exc)}")
            if time.time() >= deadline:
                return out
            time.sleep(5)
            continue
        out.extend(obj(i) for i in (res.data or []))
        meta = obj(res.meta)
        cursor = meta.get("next_cursor") or meta.get("cursor")
        if not cursor or time.time() >= deadline:
            return out


def executed_rows(dataset: str, report: Dict[str, Any]) -> List[Dict[str, Any]]:
    """镜像覆盖口径:jd 两套件 document["cases"] 本就是执行行;dify 的 case_results
    混着 skip/not-run——过滤走 shim 的 is_executed_row 单源(conftest 同源),漂移即假红。"""
    import dify_eval_env as denv  # type: ignore[import-not-found]  # 运行期 sys.path seam

    rows = report.get("cases")
    if rows is None:
        rows = [r for r in (report.get("case_results") or []) if denv.is_executed_row(r)]
    return rows or []


def norm_score(s: Dict[str, Any]) -> Tuple[Any, str]:
    dtype = str(s.get("data_type") or "").upper()
    return s.get("value"), dtype


def meta_same(local: Any, got: Any) -> bool:
    """trace metadata 过 OTel 属性通道会被字符串化(True→'true'、0.85→'0.85',
    活体实测),等值比对要先归一类型——否则 .8 永远假红。"""
    if isinstance(local, bool):
        return str(got).lower() == str(local).lower()
    if isinstance(local, (int, float)):
        try:
            return abs(float(local) - float(got)) < 1e-9
        except (TypeError, ValueError):
            return False
    return str(local) == str(got)


def same_value(local: Any, platform: Any) -> bool:
    if isinstance(local, bool) or isinstance(platform, bool):
        return bool(local) == bool(platform)
    if isinstance(local, (int, float)) and isinstance(platform, (int, float)):
        return abs(float(local) - float(platform)) < 1e-9
    return str(local) == str(platform)


# ------------------------------------------------------------------ 对账

def reconcile(
    key: str, report: Dict[str, Any], client, started_at: Optional[dt.datetime] = None
) -> None:
    import dify_eval_env as denv  # type: ignore[import-not-found]  # 运行期 sys.path seam(mypy 看不到 dify 目录)

    spec = SUITES[key]
    dataset = spec["dataset"]
    meta = report.get("_meta") or {}
    mirror = meta.get("langfuse_mirror")
    check(f"{key}.1 报告带 langfuse_mirror 段(init 已激活)", mirror is not None, str(mirror))
    check(
        f"{key}.2 报告 mirror_error 为空(AC4:任何镜像缺口的现场留痕)",
        meta.get("mirror_error") in (None, ""),
        str(meta.get("mirror_error"))[:200],
    )
    if not mirror or not mirror.get("run_name"):
        return
    if not mirror.get("mirrored_cases"):
        # 全基础设施 skip → 本地就没镜像任何 trace,平台无 run 是正确行为,
        # 但 AC5 要的是"全量四线跑分"——0 执行本身就是演练红,不等轮询超时
        check(f"{key}.3 全量执行并镜像", False, "本地镜像 0 条用例(套件全被基础设施跳过?)")
        return

    # 窗口下界用会话启动时刻(主程序传入),不再"now-1h"拍脑袋——慢机上套件跑超 1 小时也不丢 run
    run = wait_for_run(client, mirror["run_name"], started_at or dt.datetime.now(dt.timezone.utc))
    if run is None:
        check(f"{key}.3 平台可查 run {mirror['run_name']}", False, "轮询超时未出现(读回层失联?)")
        return
    check(
        f"{key}.3 平台 run 存在且 dataset/experiment id 对得上",
        run.get("id") == mirror.get("experiment_id") and run.get("dataset_id") == mirror.get("dataset_id"),
        f"run.id={run.get('id')} vs exp={mirror.get('experiment_id')}",
    )

    items = fetch_items(client, run["id"])
    got_cases = {i.get("experiment_item_id") for i in items}
    rows = executed_rows(dataset, report)
    expected_item_ids = {
        denv._stable_item_id(dataset, str(row.get("case_id"))) for row in rows
    }
    missing = expected_item_ids - got_cases
    check(
        f"{key}.4 逐 case 镜像 trace 齐全({len(expected_item_ids)} 条)",
        not missing,
        f"缺 {len(missing)} 条 item;平台共读回 {len(items)}",
    )
    envs = {str(i.get("environment")) for i in items if i.get("environment")}
    check(f"{key}.5 镜像 item 全在 evaluation 环境(AC1)", envs == {"evaluation"}, str(sorted(envs)))

    # 逐指标一致:行分数(=shim 事实源)→ 平台 item 分数
    by_item_id = {i.get("experiment_item_id"): i for i in items}
    mismatches: List[str] = []
    for row in rows:
        cid = str(row.get("case_id"))
        item = by_item_id.get(denv._stable_item_id(dataset, cid))
        if item is None:
            continue  # 缺件已在 .4 记红
        platform_scores = {}
        for s in (item.get("scores") or []):
            d = obj(s)
            platform_scores[str(d.get("name"))] = norm_score(d)
        for name, value, dtype in denv._row_score_values(dataset, row):
            got = platform_scores.get(name)
            if got is None:
                mismatches.append(f"{cid}.{name} 平台缺分")
            elif not same_value(value, got[0]) or got[1] != dtype:
                mismatches.append(f"{cid}.{name} 本地={value!r}/{dtype} 平台={got[0]!r}/{got[1]}")
    check(
        f"{key}.6 本地 JSON 与平台镜像逐指标一致(分数名=报告字段名)",
        not mismatches,
        "; ".join(mismatches[:4]) or f"{sum(1 for r in rows if r.get('case_id'))} 行对账通过",
    )

    # summary → run 级分(dataset_run_id join 的读回证明)
    summary = report.get("summary") or (report if dataset == "dify-deepeval" else {})
    run_scores = {}
    for s in (run.get("scores") or []):
        d = obj(s)
        run_scores[str(d.get("name"))] = norm_score(d)
    if not run_scores:
        # experiments.list 默认 fields 不含 scores(活体实测 null)——统一用
        # scores.get_many(experiment_id=) 补读 run 级分(dataset_run_id join 的证明面)
        res = client.api.scores.get_many(
            experiment_id=run["id"],
            from_timestamp=dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=6),
            limit=100,
        )
        run_scores = {str(obj(s).get("name")): norm_score(obj(s)) for s in (res.data or [])}
    sum_mismatch: List[str] = []
    for metric in denv._SUMMARY_SCORES.get(dataset, ()):
        local = summary.get(metric)
        if not denv._is_number(local):
            continue  # shim 单源口径:None/布尔不算 run 级数值分(旧内联写法布尔漏网→假 FAIL)
        got = run_scores.get(metric)
        if got is None:
            sum_mismatch.append(f"{metric} 平台缺 run 级分")
        elif not same_value(local, got[0]):
            sum_mismatch.append(f"{metric} 本地={local} 平台={got[0]}")
    check(
        f"{key}.7 summary 指标挂 run 级且同值({len(denv._SUMMARY_SCORES.get(dataset, ()))} 名单)",
        not sum_mismatch and bool(run_scores),
        "; ".join(sum_mismatch[:4]) or f"run 级分 {len(run_scores)} 条",
    )

    # 旧版 A/B 数据进 trace metadata(AC3;jd-generate 才有 old_* 全量)
    if dataset == "jd-generate-query" and rows:
        probe = next((r for r in rows if r.get("old_output")), None)
        if probe:
            item = by_item_id.get(denv._stable_item_id(dataset, str(probe["case_id"])))
            imeta = obj((item or {}).get("metadata"))
            check(
                f"{key}.8 旧版 A/B 数据在镜像 trace metadata(AC3)",
                "old_output" in imeta and meta_same(probe.get("old_rule_score"), imeta.get("old_rule_score")),
                f"metadata keys={sorted(imeta)[:8]}…",
            )


def main() -> int:
    from app.core.config import settings

    import dify_eval_env as denv  # type: ignore[import-not-found]  # 运行期 sys.path seam(mypy 看不到 dify 目录)

    client, err = denv._build_client()
    if err or client is None:
        print(f"FAIL: 评估镜像 client 构造失败:{err};检查 .env LANGFUSE_*")
        return 1
    try:
        ok = client.auth_check()
    except Exception as exc:
        ok = False
        err = f"{type(exc).__name__}: {exc}"
    if not ok:
        print(f"FAIL: Langfuse auth_check 未通过(key/平台):{err or ''}")
        return 1
    print(f"平台可达:{settings.LANGFUSE_BASE_URL}(environment=evaluation 镜像面)")

    selected = [s for s in (os.getenv("P6_SUITES") or "dify,jd_generate,jd_parse").split(",") if s.strip()]
    unknown = set(selected) - set(SUITES)
    if unknown:
        print(f"FAIL: P6_SUITES 含未知套件 {sorted(unknown)}")
        return 1

    start = dt.datetime.now(dt.timezone.utc)
    tmpdir = Path(tempfile.mkdtemp(prefix="p6_eval_mirror_"))
    before = tracked_reports()
    try:
        for key in selected:
            print(f"\n=== 跑分 {key}(全量活体) ===")
            report, note = run_suite(key, tmpdir)
            if report is None:
                check(f"{key}.0 套件跑分产出本地报告", False, note)
                continue
            check(f"{key}.0 套件跑分产出本地报告", True, note)
            reconcile(key, report, client, start)
    finally:
        # 新增时间戳报告移入 KEEP_DIR 留证(AC5 事后对账要本地 JSON);
        # tracked latest 还原;datasets 是长期资产(幂等 upsert)不动
        KEEP_DIR.mkdir(parents=True, exist_ok=True)
        for path in sorted(tracked_reports() - before):
            try:
                shutil.move(path, str(KEEP_DIR / Path(path).name))
            except OSError:
                pass
        subprocess.run(
            ["git", "checkout", "--", "evals/reports/dify_eval_latest.json"],
            cwd=BACKEND_ROOT, capture_output=True,
        )
        client.flush()
        print(f"\n本地对账证据留存:{KEEP_DIR}")

    print(f"\nUI: {settings.LANGFUSE_BASE_URL} →Datasets→ jd-generate-query / jd-parse / dify-deepeval")
    if FAILURES:
        print(f"FAILED {len(FAILURES)}: {FAILURES}")
    else:
        print("ALL PASS(镜像逐指标一致 + evaluation 环境 + 旧版 A/B metadata 全部活体坐实)")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
