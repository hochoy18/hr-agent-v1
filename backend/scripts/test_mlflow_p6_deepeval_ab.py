#!/usr/bin/env python3
# ⚠️ 已失活(Issue #19 / PR-2,2026-12-11):settings.MLFLOW_PROMPTS_* 与
# linkedPrompts 内部 API 已删,本脚本现跑必炸;断言的 registry 面证据已换轨
# 至 scripts/test_langfuse_p2_prompts.py。全量改写 test_langfuse_p0–p10 归
# PR-3(docs/plan-langfuse-migration.md §3),届时删除本文件。
"""T6 真实环境自测:deepeval A/B + 一致性漂移演练(Issue #7)。

    .venv/bin/python scripts/test_mlflow_p6_deepeval_ab.py

前置:本地 MLflow server 已启动(见 docs/runbook-mlflow.md)。
真连 Dify/裁判的一段可用 `P6_SKIP_LIVE_AB=1` 跳过(其余全为本地 registry 演练)。

验证项(对齐 Issue #7 验收标准):
  1. AC2 红绿闭环走**真实 CLI**:`sync_prompts.py --check` 基线 0 → 注册临时漂移版本
     (模拟 UI 手改)→ 1 且点名 → `run_sync` 对齐 → 0 → 删演练版本终态回 Git;
  2. AC1 钉注入机制:同一进程内 `PROMPT=judge.dify_eval@vN` 两轮 eval_trace,
     trace 的 linkedPrompts 分别指两个版本(版本标签),@production 不被牵连;
     钉到已删版本 = loader 回退+pinned、preflight 判红(绝不冒充);
  3. harness 门:畸形/未知名注入 → pytest UsageError(配置问题必须红);
     合法注入 → 强制落盘报告的 _meta.prompt.resolved_versions 记录实际版本;
  4. AC1 全链路:同一用例(jd_001)在两个 prompt 版本下各跑一轮活体评估 →
     两份报告的 resolved_versions 不同、裁判分数各自入档、eval 实验里的 trace
     按 linkedPrompts 可区分版本——即"同一 experiment 内可比对的 A/B 记录";
  5. AC3:`--check`/`run_check`/一致性测试共用 check_drift 的事实,由 CLI 与
     pytest 在**同一漂移现场**给出同判据结果钉住(演练版本存在期间两者同红)。
纪律(p2–p5 同款,p5 的 try/finally 写法):0–5 节整个变更窗口在 try 内,finally
必清理——中途异常也不留 registry 演练版本、PROMPT 注入、报告文件;终态 == Git;
flush(terminate=True) 只在最后;读回 trace 在删版本之前。
"""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(BACKEND_ROOT / "tests" / "dify_deepeval"))

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
for _k in ("PROMPT", "EVAL_MLFLOW_TRACE", "EVAL_MLFLOW_EXPERIMENT"):
    os.environ.pop(_k, None)  # 演练自己管注入,不被外层 shell 污染

FAILURES: list[str] = []
JUDGE = "judge.dify_eval"
LIVE_CASE = "jd_001_multimodal_cv_engineer"
REPORT_DIR = BACKEND_ROOT / "evals" / "reports"


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


# mlflow 3.18 实测(6b 首次 FAIL 的根因):`mlflow.set_experiment()` 会把实验 id 写进
# os.environ["MLFLOW_EXPERIMENT_ID"] 供子进程继承(fluent.py:282)。演练进程切到
# *-deepeval 实验后,若再继承 MLFLOW_EXPERIMENT_NAME(部署 shell 常见),sync CLI 的
# set_experiment("hr-ai") 会撞 mlflow 的 name/id 一致性校验直接抛错。sync/check CLI 是
# 发布动作,语义上必须等价于"工程师的普通 shell",故演练起子进程时剔除这两个变量。
_HERMETIC_POP = ("MLFLOW_EXPERIMENT_ID", "MLFLOW_EXPERIMENT_NAME")


def run_cli(*args: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in _HERMETIC_POP}
    return subprocess.run(
        [sys.executable, "scripts/sync_prompts.py", *args],
        cwd=BACKEND_ROOT, capture_output=True, text=True, timeout=timeout, env=env,
    )


def fetch_trace(mlflow, request_id: str, timeout: float = 30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            trace = mlflow.get_trace(request_id)
            if trace and trace.data and trace.data.spans:
                return trace
        except Exception:
            pass
        time.sleep(1)
    return None


# mlflow 3.18 实测:span 属性里 linkedPrompts 是 **Python repr**(单引号、version 为
# 字符串),trace tags 镜像才是 JSON——两种序列化都要吃
_LINKED_RE = re.compile(r"['\"]name['\"]\s*:\s*['\"]([^'\"]+)['\"][^}]*?['\"]version['\"]\s*:\s*['\"]?(\d+)")


def linked_prompts(trace) -> dict:
    """mlflow.linkedPrompts → {name: version}(AC1 的版本标签判据)。

    根 span 属性优先,读不到退回 trace 标签(mlflow 会把同名信息镜像到 tags);
    JSON → ast.literal_eval → 宽松正则三级解析。
    """
    if trace is None:
        return {}
    attrs = trace.data.spans[0].attributes if (trace.data and trace.data.spans) else {}
    raw = str(attrs.get("mlflow.linkedPrompts") or "")
    if raw in ("", "None"):
        raw = str((getattr(trace.info, "tags", None) or {}).get("mlflow.linkedPrompts", "") or "")
    import ast

    items: object = None
    for loader_fn in (json.loads, ast.literal_eval):
        try:
            items = loader_fn(raw)
            break
        except Exception:
            continue
    if isinstance(items, list):
        return {str(i["name"]): int(str(i["version"])) for i in items
                if isinstance(i, dict) and i.get("name") and i.get("version") is not None}
    return {m.group(1): int(m.group(2)) for m in _LINKED_RE.finditer(raw)}


def pytest_run(args: list[str], env_extra: dict, timeout: float = 90.0) -> subprocess.CompletedProcess:
    # 同样剔除演练进程 set_experiment 泄漏的实验变量:评估子进程应只靠 harness
    # 自己的 init_eval_mlflow 指实验(等价于工程师的普通 shell)
    env = {k: v for k, v in os.environ.items() if k not in _HERMETIC_POP}
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "pytest", *args],
        cwd=BACKEND_ROOT, capture_output=True, text=True, timeout=timeout, env=env,
    )


def existing_reports() -> set:
    return set(glob.glob(str(REPORT_DIR / "dify_eval_2*.json")))


def new_reports(before: set) -> list:
    return sorted(existing_reports() - before)


def main() -> int:
    import httpx

    from app.core.config import settings
    from app.prompts import loader
    from app.prompts.catalog import JUDGE_DIFY_EVAL_SYSTEM
    from app.prompts.loader import SOURCE_FALLBACK, load_prompt
    from app.prompts.sync import STATUS_IN_SYNC, run_check, run_sync

    health = None
    try:
        health = httpx.get(f"{settings.MLFLOW_TRACKING_URI.rstrip('/')}/health", timeout=2.0).status_code
    except Exception:
        pass
    if health != 200:
        print(f"FAIL: MLflow server 不可达({settings.MLFLOW_TRACKING_URI}),见 docs/runbook-mlflow.md")
        return 1

    import mlflow
    import mlflow.genai
    from mlflow.tracking import MlflowClient

    import dify_eval_env as denv

    mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
    client = MlflowClient()
    start_stamps = existing_reports()  # 仓库已有历史报告(git 跟踪),清理只动演练新增的

    # p5 同款纪律:演练中途异常也必须回到"registry/工作树 == Git"。所有
    # register_prompt 走 reg_drill 记入 drill_versions,0–5 节整体包 try,
    # 清理(原第 6 步)放 finally——已正常删除的版本在 bulk delete 里静默跳过。
    drill_versions: list[int] = []
    baseline = production = -1  # 第 0 节前就异常时的占位(6a 会红并说明,不带出 NameError)
    crashed = True

    def reg_drill(**kwargs):
        pv = mlflow.genai.register_prompt(**kwargs)
        drill_versions.append(int(pv.version))
        return pv

    def cleanup() -> None:
        """第 6 步:注入/缓存/实验态复位,删净演练版本,报告回 committed 状态。"""
        os.environ.pop("PROMPT", None)
        loader.clear_prompt_cache()
        denv._mlflow_active = False
        for v in drill_versions:
            try:
                client.delete_prompt_version(JUDGE, v)
            except Exception as exc:
                if "DOES_NOT_EXIST" not in str(exc):  # 正常步骤里已删过
                    print(f"  [warn] 删除演练版本 v{v} 失败: {exc}")
        # 实测(3.18):删除版本后 latest 指针立即回退,无需轮询(此前"收敛窗口"
        # 实为子进程继承了 set_experiment 写出的 MLFLOW_EXPERIMENT_ID,见 run_cli 注释)
        final = load_prompt(JUDGE)  # 无注入 → 默认 @production,应仍指基线
        check("6a. 标记版本删除后默认解析回 @production 基线",
              final.version == production and final.source != SOURCE_FALLBACK,
              f"v{final.version} source={final.source}")
        p = run_cli("--check")
        check("6b. 全量 --check 终态绿(registry == Git)", p.returncode == 0,
              f"exit={p.returncode} " + " | ".join(p.stdout.strip().splitlines()[-2:] or ["(无 stdout)"])
              + (" STDERR: " + p.stderr.strip()[-300:] if p.stderr.strip() else ""))
        subprocess.run(["git", "checkout", "--", "evals/reports/dify_eval_latest.json"], cwd=BACKEND_ROOT)
        drill_stamps = sorted(existing_reports() - start_stamps)  # 只删演练新增,历史报告(git 跟踪)不动
        for path in drill_stamps:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        check("6c. 演练报告文件清理,工作树 evals/reports 回 committed 状态",
              not (existing_reports() - start_stamps), f"新增残留 {drill_stamps}")

    try:
        # ---- 0. 基线:registry == Git,记录 judge 基线版本 ----
        findings = run_check()
        check("0a. 基线 --check 全绿(12 项 in_sync)",
              all(f.status == STATUS_IN_SYNC for f in findings),
              "; ".join(f.name for f in findings if f.status != STATUS_IN_SYNC) or "12/12")
        baseline = int(mlflow.genai.load_prompt(JUDGE).version)
        production = int(mlflow.genai.load_prompt(f"prompts:/{JUDGE}@production").version)
        print(f"  judge 基线: latest=v{baseline} @production=v{production}")

        # ---- 1. AC2 红绿闭环(真实 CLI --check;演练版本用完即删) ----
        drift_pv = reg_drill(
            name=JUDGE, template=[{"role": "system", "content": "【P6-DRILL】UI 手改,未回流 Git"}],
            commit_message="T6 漂移演练临时版本(演练后删除)", tags={"note": "drift-drill", "git_sha": "DRILL-NOT-FROM-GIT"},
        )
        v_drift = int(drift_pv.version)
        p = run_cli("--check", "--names", JUDGE)
        check("1a. 漂移未 sync → sync_prompts.py --check 退出 1 且点名",
              p.returncode == 1 and f"[drift] {JUDGE}" in p.stdout and f"v{v_drift}" in p.stdout,
              f"exit={p.returncode} " + p.stdout.strip().splitlines()[0])
        # AC3:同一漂移现场,pytest 一致性测试与 --check 同判据(run_check=check_drift 同实现)。
        # 与其余 pytest 调用同走 pytest_run,继承 hermetic 环境(等价工程师普通 shell)
        pytest_out = pytest_run(
            ["tests/test_prompt_consistency.py", "-q", "--no-header", "-x"], {}, timeout=120,
        )
        check("1b. AC3 同一漂移现场:一致性测试与 --check 同判据(测试也红并点名)",
              pytest_out.returncode != 0 and JUDGE in pytest_out.stdout and "已漂移" in pytest_out.stdout,
              f"exit={pytest_out.returncode}")
        run_sync(names=[JUDGE])  # 以 Git 为准重新注册 → 对齐
        p = run_cli("--check", "--names", JUDGE)
        check("1c. run_sync 对齐后 --check 转 0",
              p.returncode == 0 and f"[ok] {JUDGE}" in p.stdout, f"exit={p.returncode}")
        v_synced = int(mlflow.genai.load_prompt(JUDGE).version)
        drill_versions.append(v_synced)  # run_sync 造的也是演练产物,纳入 finally 兜底
        for v in (v_synced, v_drift):
            try:
                client.delete_prompt_version(JUDGE, v)
            except Exception as exc:
                print(f"  [warn] 删除演练版本 v{v} 失败: {exc}")
        restored = int(mlflow.genai.load_prompt(JUDGE).version)
        check("1d. 演练版本删除,latest 回到基线 v%s(终态 == Git)" % baseline, restored == baseline, f"latest=v{restored}")

        # ---- 2. 钉注入 + trace 版本标签(同进程两轮,AC1 机制面) ----
        mark_pv = reg_drill(
            name=JUDGE,
            template=[{"role": "system", "content": f"【P6-A/B 标记 v】{JUDGE_DIFY_EVAL_SYSTEM}"}],
            commit_message="T6 A/B 演练标记版本(演练后删除)", tags={"note": "ab-drill", "git_sha": "DRILL-NOT-FROM-GIT"},
        )
        v_mark = int(mark_pv.version)
        settings.MLFLOW_PROMPTS_ENABLED = True
        settings.MLFLOW_PROMPTS_GROUPS = "global,fragments,router,chat,rag,interview,judge"
        settings.MLFLOW_PROMPTS_ALIAS = "production"
        loader.clear_prompt_cache()

        os.environ["PROMPT"] = f"{JUDGE}@{baseline}"
        # 与 conftest.setup_prompt_ab 同序:先 init 后 preflight——预检这次取数的
        # 实验关联要落 -deepeval,而不是业务主实验(init 钉 loader._tracking_uri_set)
        denv.init_eval_mlflow()
        versions_a = denv.preflight_prompt_pins()
        check("2a. preflight 产出注入证据(via 真实 registry)",
              versions_a == {JUDGE: f"{JUDGE}@v{baseline}"}, str(versions_a))
        with denv.eval_trace("p6-pin-base"):
            # span 内解析挂 linkedPrompts(AC1 的版本标签);第二轮显式 alias=production
            # 仍被注入压过(基线时 latest==production 无法区分,pin 到标记版才可证优)
            base_resolved = load_prompt(JUDGE)
            base_text = denv_judge_system()
        rid_base = mlflow.get_last_active_trace_id() or ""

        os.environ["PROMPT"] = f"{JUDGE}@{v_mark}"
        loader.clear_prompt_cache()
        with denv.eval_trace("p6-pin-mark"):
            mark_resolved = load_prompt(JUDGE, alias="production")  # 显式别名应输给注入
            mark_text = denv_judge_system()
        rid_mark = mlflow.get_last_active_trace_id() or ""
        check("2b. 两轮各钉指定版本,pinned 在、文案随版本变;注入压过显式 alias=production",
              base_resolved.version == baseline and base_resolved.pinned
              and "【P6-A/B 标记 v】" not in base_text and "【P6-DRILL】" not in base_text
              and mark_resolved.version == v_mark and mark_resolved.pinned
              and mark_text.startswith("【P6-A/B 标记 v】"),
              f"pin@{baseline}→v{base_resolved.version}, pin@{v_mark}(alias 传 production)→v{mark_resolved.version}")
        check("2c. @production 别名不被注入牵连",
              int(mlflow.genai.load_prompt(f"prompts:/{JUDGE}@production").version) == production)

        os.environ.pop("PROMPT", None)
        loader.clear_prompt_cache()
        # 钉到已删版本:loader 纪律=回退+pinned(不炸),harness 纪律=preflight 判红
        doomed_pv = reg_drill(
            name=JUDGE, template=[{"role": "system", "content": "【P6】转瞬即删"}],
            commit_message="T6 已删版本演练", tags={"note": "doomed"},
        )
        v_doomed = int(doomed_pv.version)
        client.delete_prompt_version(JUDGE, v_doomed)
        os.environ["PROMPT"] = f"{JUDGE}@{v_doomed}"
        loader.clear_prompt_cache()
        gone = load_prompt(JUDGE)
        raised = None
        try:
            denv.preflight_prompt_pins()
        except denv.EvalSetupError as exc:
            raised = str(exc)
        os.environ.pop("PROMPT", None)
        loader.clear_prompt_cache()
        check("2d. 钉到不存在版本:loader 回退+pinned 留痕,preflight 判红(绝不冒充)",
              gone.source == SOURCE_FALLBACK and gone.pinned and raised is not None
              and "未能从 registry 解析" in raised, raised or "(preflight 未报错!)")

        # ---- 3. harness 门(子进程 pytest,配置问题必须红) ----
        g = pytest_run(["tests/dify_deepeval", "-q", "--co"], {"PROMPT": JUDGE}, timeout=120)
        check("3a. 畸形注入(缺 @ref)→ pytest UsageError 红",
              g.returncode == 4 and "格式错误" in g.stdout + g.stderr, f"exit={g.returncode}")
        g = pytest_run(["tests/dify_deepeval", "-q", "--co"], {"PROMPT": "no.such@1"}, timeout=120)
        check("3b. 未知名注入 → UsageError 红",
              g.returncode == 4 and "未在 catalog" in g.stdout + g.stderr, f"exit={g.returncode}")
        before = existing_reports()
        g = pytest_run(["tests/dify_deepeval", "-q", "-k", LIVE_CASE],
                       {"PROMPT": f"{JUDGE}@{v_mark}", "DIFY_EVAL_FORCE_REPORT": "1"}, timeout=180)
        fresh = new_reports(before)
        meta_prompt = None
        if fresh:
            meta_prompt = json.loads(Path(fresh[-1]).read_text(encoding="utf-8"))["_meta"].get("prompt")
        check("3c. 合法注入离线会话:preflight+装配通过,_meta.prompt 记录实际钉到版本",
              g.returncode == 0 and meta_prompt is not None
              and meta_prompt["resolved_versions"] == {JUDGE: f"{JUDGE}@v{v_mark}"}
              and meta_prompt["mlflow_experiment"].endswith("-deepeval"),
              json.dumps(meta_prompt, ensure_ascii=False) if meta_prompt else f"exit={g.returncode} 报告={fresh}")
        g = pytest_run(["tests/dify_deepeval", "-q", "--co"], {"EVAL_MLFLOW_TRACE": "1"}, timeout=120)
        check("3d. 无注入+仅开 trace → 装配通过(实验隔离仍生效)", g.returncode == 0, f"exit={g.returncode}")

        # ---- 读回第 2 节 trace(删版本之前) ----
        mlflow.flush_trace_async_logging()
        t_base = fetch_trace(mlflow, rid_base)
        t_mark = fetch_trace(mlflow, rid_mark)
        lp_base, lp_mark = linked_prompts(t_base), linked_prompts(t_mark)
        check("4a. 两轮钉注入的 trace linkedPrompts 各指其版本(AC1:版本标签)",
              lp_base.get(JUDGE) == baseline and lp_mark.get(JUDGE) == v_mark,
              f"base→{lp_base.get(JUDGE)} mark→{lp_mark.get(JUDGE)} fetched={bool(t_base)}/{bool(t_mark)}")
        tags_mark = dict(getattr(t_mark.info, "tags", {}) or {}) if t_mark else {}
        check("4b. trace 标签给出用例与注入串(可检索维度)",
              tags_mark.get("eval_case_id") == "p6-pin-mark"
              and tags_mark.get("eval_prompt_pin") == f"{JUDGE}@{v_mark}", str(tags_mark)[:120])

        # ---- 5. 活体 A/B:同一用例两版本各一轮(可 SKIP) ----
        if os.getenv("P6_SKIP_LIVE_AB"):
            print("SKIP 5. 活体 A/B(P6_SKIP_LIVE_AB=1)")
        else:
            import dify_eval_judge as dej

            cfg_err = dej.judge_config_error()
            if cfg_err or not settings.DIFY_API_KEY:
                FAILURES.append("5a. 活体前置")
                check("5a. 活体前置(Dify 凭据 + 裁判端点)", False, cfg_err or "DIFY_API_KEY 未配置")
            else:
                reports = {}
                for tag, v in (("v_base", baseline), ("v_mark", v_mark)):
                    before = existing_reports()
                    r = pytest_run(["tests/dify_deepeval", "-k", LIVE_CASE],
                                   {"PROMPT": f"{JUDGE}@{v}", "EVAL_RUN_LIVE_DIFY": "1"}, timeout=600)
                    fresh = new_reports(before)
                    if fresh:
                        reports[tag] = json.loads(Path(fresh[-1]).read_text(encoding="utf-8"))
                    print(f"  live[{tag}] exit={r.returncode} 报告={fresh}")
                ok_ab = {"v_base", "v_mark"} <= set(reports)
                check("5b. 两轮活体各产出报告(同一 experiment)", ok_ab, str(sorted(reports)))
                if ok_ab:
                    m1, m2 = reports["v_base"]["_meta"]["prompt"], reports["v_mark"]["_meta"]["prompt"]
                    rows1, rows2 = reports["v_base"]["case_results"], reports["v_mark"]["case_results"]
                    js = [next((row.get("judge_score") for row in rows if row.get("case_id") == LIVE_CASE), None)
                          for rows in (rows1, rows2)]
                    check("5c. A/B 记录可比对:同用例、resolved_versions 不同、judge 分数各自入档",
                          m1["resolved_versions"] == {JUDGE: f"{JUDGE}@v{baseline}"}
                          and m2["resolved_versions"] == {JUDGE: f"{JUDGE}@v{v_mark}"}
                          and all(reports[k]["executed_cases"] == 1 for k in ("v_base", "v_mark"))
                          and all(isinstance(x, (int, float)) for x in js),
                          f"scores={js}")
                    exp = mlflow.get_experiment_by_name(denv.eval_experiment_name())
                    traces: list = []
                    if exp:
                        try:
                            traces = list(mlflow.search_traces(
                                experiment_ids=[exp.experiment_id],
                                filter_string=f"tags.eval_case_id = '{LIVE_CASE}'",
                                max_results=10, return_type="list", order_by=["timestamp DESC"]))
                        except Exception:
                            traces = []
                    seen = {linked_prompts(t).get(JUDGE) for t in traces[:10]}
                    check("5d. eval 实验里两版本 trace 可按 linkedPrompts 区分(AC1 全链路)",
                          baseline in seen and v_mark in seen,
                          f"experiment={exp.experiment_id if exp else '?'} versions={sorted(x for x in seen if x)}")
        crashed = False
    finally:
        cleanup()
        mlflow.flush_trace_async_logging(terminate=True)
        print(f"\nUI: {settings.MLFLOW_TRACKING_URI}  experiment: {denv.eval_experiment_name()}")
        if FAILURES:
            print(f"FAILED {len(FAILURES)}: {FAILURES}" + ("(另有演练异常,见 traceback)" if crashed else ""))
        elif crashed:
            print("FAILED: 演练进程异常(见 traceback);finally 清理已执行完毕")
        else:
            print("ALL PASS")
    return 1 if (FAILURES or crashed) else 0


def denv_judge_system() -> str:
    """评估套件的裁判 system 取词路径(dify_eval_judge._messages),钉过的版本应体现在文本里。"""
    from dify_eval_judge import QwenJudgeModel

    return QwenJudgeModel._messages("GEval 模板正文")[0]["content"]


if __name__ == "__main__":
    sys.exit(main())
