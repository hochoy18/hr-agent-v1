#!/usr/bin/env python3
# ⚠️ 已失活(Issue #19 / PR-2,2026-12-11):settings.MLFLOW_PROMPTS_* 与
# linkedPrompts 内部 API 已删,本脚本现跑必炸;断言的 registry 面证据已换轨
# 至 scripts/test_langfuse_p2_prompts.py。全量改写 test_langfuse_p0–p10 归
# PR-3(docs/plan-langfuse-migration.md §3),届时删除本文件。
"""T10 全量验收 + 治理闭环演练(Issue #11)。

    .venv/bin/python scripts/test_mlflow_p10_full_acceptance_chain.py

前置:本地 MLflow server 已启动(见 docs/runbook-mlflow.md);
`app/prompts/fragments.py` 无未提交改动(演练要临时改它一个字,收尾用 git 复原)。

验证项(对齐 Issue #11 验收标准;执行顺序与编号一致):
  0. AC1 检索确认:全量户头(35 个,含 fragments——spec "~25" 为早期估算,
     盘点定稿见 docs/prompt-inventory.md 三、计数核对)在 registry 齐、
     各有 @production 且指向与 Git 同内容的版本;sync 幂等复跑全 skip;
     .env 现场为全量白名单(总开关 true + 十六分组全开);
  1. AC2 基线:一致性测试绿——`sync_prompts.py --check` 退出 0,
     `pytest tests/test_prompt_consistency.py` 绿(活体门真跑);
  2. AC3 完整闭环 @ fragments.memory_header:
     a. 事实源改一个字(复述→复读,docstring 半角逗号不受波及、断言命中唯一);
     b. 漂移报警:`--check` 退出 1 且点名,pytest 一致性同一漂移现场同判据红
        (run_check=check_drift 单实现;留证输出);
     c. sync 出新版:CLI 同步该名字 → latest=新内容、--check 转 0;@production
        未动 → 业务照旧渲染旧文案(同步≠晋升,ADR 0001);
     d. 晋升业务生效:别名移到新版 → TTL(演练缩 5s)自然到期秒级生效,
        chat 宿主与 editing 宿主两条真实调用点都拿到新头句,宿主版本不受牵连,
        全程不发版、不重启;
     e. 回滚秒级复原:@production 指回基线版 → ≤TTL 秒回到事实源原字节;
  3. trace 按版本关联:R1/R2/R3 三段 span 的 linkedPrompts 分别记
     v_base/v_new/v_base(spec 问题陈述"trace 可与 prompt 版本关联"的核销判据);
  4. 终态归位:复原 Git 文件后 registry 反向漂移再报警(方向无关判据)→
     sync 对齐 → 删除两个演练版本 → latest/@production 回基线、渲染=事实源;
  5. 常驻门复核:一致性测试 + test_prompt_t10_full_acceptance 活体盘账在
     终态全绿(验收不是一次性烟花,是留下来的门)。
纪律(p6/p9 同款):整个变更窗口 try/finally——中途异常也复原文件、删净演练
版本、复位进程内配置;flush_trace_async_logging(terminate=True) 只在最后;
读回 trace 在删版本之前。

p10 首跑教训:mlflow 自带 PromptCache(别名 TTL 60s、版本号 TTL=∞),脚本
自己的 `mlflow.genai.load_prompt` 直读必须 `cache_ttl_seconds=0`——否则读到
上一秒还缓存的 latest,把基线版本误当演练版本删掉(别名随软删一起消失)。
业务侧 loader 早已 cache_ttl_seconds=0(app/prompts/loader.py),不受影响。
删除前还做版本算术断言(latest_now>v_base、v_restore>v_base 且互不相同——
版本号跳过软删墓碑,相邻性不成立),删除后逐一回读确认真消失——对基线户头
的任何误删都当场熔断。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
os.environ.pop("PROMPT", None)  # 钉注入会旁路白名单/别名,演练必须纯净现场

FAILURES: list[str] = []

FRAGMENT = "fragments.memory_header"
FRAGMENTS_FILE = "app/prompts/fragments.py"
OLD_MARK = "，不要逐字复述"   # 全角逗号——fragments.py 内唯一(docstring 用半角)
NEW_MARK = "，不要逐字复读"
FULL_GROUPS = (
    "global,fragments,router,chat,rag,interview,judge,exam,resume,email,"
    "jd,criteria,editing,resources,kb,docs"
)
DRILL_TTL = 5      # 演练把 TTL 缩到 5s 观察自然到期(生产 60s=最迟 60s)
MEM = "用户: 帮我生成JD\n助手: 好的，已完成"
MSG = "写一封面试邀约邮件"
EDIT_MSG = "把薪资范围改成 40-60K"

# mlflow 3.18 实测(p6 同源):set_experiment 会把实验 id 写进环境供子进程继承,
# 与继承的 NAME 不一致时子进程直接抛 name/id mismatch——跨进程等价"工程师普通 shell"。
_HERMETIC_POP = ("MLFLOW_EXPERIMENT_ID", "MLFLOW_EXPERIMENT_NAME")


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def run_cli(*args: str, timeout: float = 180.0) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in _HERMETIC_POP}
    return subprocess.run(
        [sys.executable, "scripts/sync_prompts.py", *args],
        cwd=BACKEND_ROOT, capture_output=True, text=True, timeout=timeout, env=env,
    )


def pytest_run(args: list[str], timeout: float = 180.0) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in _HERMETIC_POP}
    return subprocess.run(
        [sys.executable, "-m", "pytest", *args],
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


_LINKED_RE = re.compile(
    r"['\"]name['\"]\s*:\s*['\"]([^'\"]+)['\"][^}]*?['\"]version['\"]\s*:\s*['\"]?(\d+)")


def linked_prompts(trace) -> dict:
    """mlflow.linkedPrompts → {name: version}(p6 同款三级解析:JSON→repr→正则)。"""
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


def main() -> int:
    import httpx

    from app.core.config import settings

    health = None
    try:
        health = httpx.get(f"{settings.MLFLOW_TRACKING_URI.rstrip('/')}/health", timeout=2.0).status_code
    except Exception:
        pass
    if health != 200:
        print(f"FAIL: MLflow server 不可达({settings.MLFLOW_TRACKING_URI}),见 docs/runbook-mlflow.md")
        return 1
    dirty = subprocess.run(["git", "diff", "--quiet", "--", FRAGMENTS_FILE], cwd=BACKEND_ROOT)
    if dirty.returncode != 0:
        print(f"FAIL: {FRAGMENTS_FILE} 有未提交改动,演练会用 git 复原把它抹掉——先提交或还原")
        return 1

    import mlflow
    import mlflow.genai
    from mlflow.tracking import MlflowClient

    from app.prompts import loader
    from app.prompts.catalog import PROMPTS
    from app.prompts.fragments import MEMORY_HEADER
    from app.prompts.sync import template_sha256

    # AC 现场证据:.env 读进来的运行时配置(脚本随后会自行覆写,不影响本快照)
    env_enabled, env_groups = settings.MLFLOW_PROMPTS_ENABLED, settings.MLFLOW_PROMPTS_GROUPS
    env_alias = settings.MLFLOW_PROMPTS_ALIAS

    settings.MLFLOW_PROMPTS_ENABLED = True
    settings.MLFLOW_PROMPTS_GROUPS = FULL_GROUPS
    settings.MLFLOW_PROMPTS_ALIAS = "production"
    loader.clear_prompt_cache()

    mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
    mlflow.set_experiment(f"{settings.MLFLOW_EXPERIMENT_NAME}-p10-acceptance")
    loader._tracking_uri_set = True  # 脚本已设 URI+实验,防 loader 首取数切走活跃实验
    client = MlflowClient()
    all_names = list(PROMPTS)
    orig_sha = template_sha256(PROMPTS[FRAGMENT].template)
    env_ttl = settings.MLFLOW_PROMPTS_CACHE_TTL_SECONDS

    def load_fresh(name_or_uri):
        """直读 registry,旁路 mlflow 内建 PromptCache(别名 60s/版本 ∞)。"""
        return mlflow.genai.load_prompt(name_or_uri, cache_ttl_seconds=0)

    drill_versions: list[int] = []   # 演练期间产生的非基线版本(v_new、v_restore;登记前均已算术断言)
    file_edited = False
    v_base: int | None = None

    def edit_fragments_file() -> None:
        nonlocal file_edited
        path = BACKEND_ROOT / FRAGMENTS_FILE
        text = path.read_text(encoding="utf-8")
        assert text.count(OLD_MARK) == 1, "唯一性前提被破坏:全角逗号版头句不止一处"
        path.write_text(text.replace(OLD_MARK, NEW_MARK), encoding="utf-8")
        file_edited = True

    def restore_fragments_file() -> None:
        if file_edited:
            subprocess.run(["git", "checkout", "--", FRAGMENTS_FILE], cwd=BACKEND_ROOT, check=True)
            file = (BACKEND_ROOT / FRAGMENTS_FILE).read_text(encoding="utf-8")
            assert OLD_MARK in file and NEW_MARK not in file, "git 复原失败"

    def render_hosts() -> tuple[str, str]:
        """两个真实消费宿主各渲染一次:chat 兜底宿主(直接组合片段)+
        editing 解析宿主(经 _format_memory_for_prompt 扇出口径)。"""
        from app.agent.chains.core import _AgentServiceCoreMixin
        from app.prompts.editing import build_jd_request_parse_prompt

        core = object.__new__(_AgentServiceCoreMixin)
        chat_prompt = core._build_memory_augmented_prompt(MSG, MEM)
        section = core._format_memory_for_prompt(MEM)
        edit_prompt = build_jd_request_parse_prompt(section, EDIT_MSG)
        return chat_prompt, edit_prompt

    def wait_for_version(target: int, limit: float = 30.0) -> "float | None":
        """不清缓存、等 TTL 自然到期——模拟线上在跑的请求流(不发版不重启的判据)。"""
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < limit:
            r = loader.load_prompt(FRAGMENT)
            if r.version == target:
                return time.perf_counter() - t0
            time.sleep(0.2)
        return None

    rids: dict[str, str] = {}
    versions: dict[str, int] = {}
    try:
        # ---- 0. AC1 检索确认:sync 幂等 + 全量户头 @production 盘账 ----
        from app.prompts.sync import run_sync

        actions = run_sync(names=all_names)
        registered = [a.name for a in actions if a.action == "register"]
        rerun = run_sync(names=all_names, dry_run=True)
        check("0a. AC1 sync 幂等(全量 35 户 dry-run 重跑 = 全 skip)",
              all(a.action == "skip" for a in rerun),
              f"本轮新注册: {registered or '无(此前已同步)'}")
        check("0b. AC1 .env 现场:总开关 true + 十六分组全开",
              env_enabled and {g.strip() for g in env_groups.split(",") if g.strip()}
              == {g.strip() for g in FULL_GROUPS.split(",")},
              f"ENABLED={env_enabled} GROUPS={env_groups[:60]}…")

        reg_names = {p.name for p in mlflow.genai.search_prompts()}
        check("0c. AC1 registry 检索=名册(含 fragments;无缺、无游离户头)",
              reg_names == set(all_names),
              f"registry {len(reg_names)} 个/catalog {len(all_names)} 个;"
              f"缺 {sorted(set(all_names) - reg_names)} 游离 {sorted(reg_names - set(all_names))}")
        alias_bad, prod_map = [], {}
        for n in sorted(all_names):
            latest = load_fresh(n)
            prod = load_fresh(f"prompts:/{n}@production")
            if prod is None:
                alias_bad.append(f"{n}: 无 @production")
            elif template_sha256(prod.template) != template_sha256(PROMPTS[n].template):
                alias_bad.append(f"{n}: @production v{prod.version} 内容≠Git")
            else:
                prod_map[n] = int(prod.version)
        check("0d. AC1 全量 @production 齐且=Git 内容(治理闭环终态)",
              not alias_bad, "; ".join(alias_bad) or f"{len(prod_map)}/{len(all_names)} 户通过")
        v_base = prod_map.get(FRAGMENT)
        check("0e. AC1 fragments.memory_header 基线可读",
              v_base is not None, f"基线 v{v_base}" if v_base else "(盘账失败)")
        if v_base is None:
            return 1

        # ---- 1. AC2 基线绿(一致性测试 + CLI --check 同判据) ----
        p = run_cli("--check")
        check("1a. AC2 基线 sync_prompts.py --check 全量绿",
              p.returncode == 0 and "异常 0 个" in p.stdout,
              p.stdout.strip().splitlines()[-1] if p.stdout else f"exit={p.returncode}")
        g = pytest_run(["tests/test_prompt_consistency.py", "-q", "--no-header"])
        check("1b. AC2 基线一致性测试绿(活体门真跑)",
              g.returncode == 0 and "skipped" not in g.stdout.splitlines()[-1],
              g.stdout.strip().splitlines()[-1] if g.stdout else f"exit={g.returncode}")

        # ---- 2a/2b. AC3 改文案 → 漂移报警(留证:CLI 点名 + pytest 同现场红) ----
        edit_fragments_file()
        p = run_cli("--check", "--names", FRAGMENT)
        drift_line = next((ln for ln in p.stdout.splitlines() if FRAGMENT in ln), "")
        check("2a. 漂移报警:事实源改一字未 sync → --check 退出 1 且点名",
              p.returncode == 1 and f"[drift] {FRAGMENT}" in p.stdout,
              f"exit={p.returncode} | {drift_line}")
        g = pytest_run(["tests/test_prompt_consistency.py", "-q", "--no-header", "-x"])
        check("2b. 同一漂移现场:一致性测试也红并点名(run_check=check_drift 单实现)",
              g.returncode != 0 and FRAGMENT in g.stdout and "已漂移" in g.stdout,
              f"exit={g.returncode};命中行:" + next(
                  (ln.strip() for ln in g.stdout.splitlines() if "已漂移" in ln), "(未捕获)"))

        # ---- 2c. sync 出新版(事实源改了没发版,注册表追上;@production 不动) ----
        p = run_cli("--names", FRAGMENT)
        latest_now = int(load_fresh(FRAGMENT).version)
        new_sha = subprocess.run(
            [sys.executable, "-c",
             "import sys;sys.path.insert(0,'.');from app.prompts.catalog import PROMPTS;"
             "from app.prompts.sync import template_sha256;"
             f"print(template_sha256(PROMPTS['{FRAGMENT}'].template))"],
            cwd=BACKEND_ROOT, capture_output=True, text=True, timeout=60).stdout.strip()
        prod_still = int(load_fresh(f"prompts:/{FRAGMENT}@production").version)
        registry_sha = template_sha256(load_fresh(FRAGMENT).template)
        # 熔断:新版本必须严格大于基线才登记为可删对象(首跑误删基线的教训)。
        # 注意版本号会跳过软删墓碑(删过的 v5/v6 不再复用),相邻性不成立,只断言单调。
        if latest_now <= v_base:
            raise RuntimeError(f"sync 后 latest=v{latest_now} ≤ 基线 v{v_base},终止")
        drill_versions.append(latest_now)
        check("2c. sync 出新版:latest 前进(跳墓碑),内容 hash=改后事实源,@production 不动",
              p.returncode == 0 and latest_now > v_base and bool(new_sha)
              and new_sha == registry_sha and prod_still == v_base,
              f"latest v{v_base}→v{latest_now};@production 仍 v{prod_still};"
              f"sha={new_sha[:12]} vs registry={registry_sha[:12]}")
        p2 = run_cli("--check")
        check("2d. sync 后 --check 转 0(方向=事实源超前,报警解除)",
              p2.returncode == 0, p2.stdout.strip().splitlines()[-1])

        # ---- 2e. 晋升前:业务仍旧文案(同步≠晋升,人工纪律的机器证据) ----
        loader.clear_prompt_cache()
        with mlflow.start_span(name="p10-R1-before-promotion"):
            chat1, edit1 = render_hosts()
        rids["r1"] = mlflow.get_last_active_trace_id() or ""
        r1 = loader.load_prompt(FRAGMENT)
        check("2e. 未晋升不生效:新版本已 sync,业务渲染仍为旧头句",
              r1.version == v_base and MEMORY_HEADER in chat1 and "复读" not in chat1
              and MEMORY_HEADER in edit1 and "复读" not in edit1,
              f"解析 v{r1.version} source={r1.source}")

        # ---- 2f. 晋升 → 业务生效(≤TTL 秒、不发版、不重启) ----
        mlflow.genai.set_prompt_alias(FRAGMENT, "production", latest_now)
        settings.MLFLOW_PROMPTS_CACHE_TTL_SECONDS = DRILL_TTL
        loader.clear_prompt_cache()
        loader.load_prompt(FRAGMENT)  # 回温旧版本,模拟在跑的请求流(此后只等自然到期)
        seen = wait_for_version(latest_now)
        host_ver = {n: loader.load_prompt(n) for n in
                    ("chat.answer_with_memory", "global.system", "rag.answer")}
        with mlflow.start_span(name="p10-R2-after-promotion"):
            chat2, edit2 = render_hosts()
        rids["r2"] = mlflow.get_last_active_trace_id() or ""
        check("2f. 晋升后秒级生效:chat/editing 两宿主都拿到新头句,不发版不重启",
              seen is not None and MEMORY_HEADER.replace("复述", "复读") in chat2
              and "复读" in chat2 and "复述" not in chat2 and "复读" in edit2,
              f"v{v_base}→v{latest_now} 生效 {seen:.1f}s(≤TTL={DRILL_TTL}s)" if seen else "30s 内未生效")
        check("2g. 别名移动只作用片段户头:宿主与他组版本不受牵连",
              all(o.version is not None and o.source != loader.SOURCE_FALLBACK for o in host_ver.values()),
              str({n: f"v{o.version}" for n, o in host_ver.items()}))

        # ---- 2h. 回滚:@production 指回基线版 → 秒级复原 ----
        mlflow.genai.set_prompt_alias(FRAGMENT, "production", v_base)
        rolled = wait_for_version(v_base)
        with mlflow.start_span(name="p10-R3-after-rollback"):
            chat3, edit3 = render_hosts()
        rids["r3"] = mlflow.get_last_active_trace_id() or ""
        check("2h. 回滚秒级复原:@production 移回基线版,渲染回到事实源原字节",
              rolled is not None and chat3 == chat1 and edit3 == edit1
              and "复读" not in chat3,
              f"回滚生效 {rolled:.2f}s(≤TTL={DRILL_TTL}s)" if rolled else "30s 内未回滚")

        # ---- 3. trace 按版本关联(读回在删版本之前) ----
        print("\n>> flush 并读回三段 trace")
        mlflow.flush_trace_async_logging()
        traces = {k: fetch_trace(mlflow, rid) for k, rid in rids.items()}
        lp = {k: linked_prompts(t) for k, t in traces.items()}
        check("3a. trace 可见片段版本且随晋升变化(spec:trace 可按版本关联)",
              lp["r1"].get(FRAGMENT) == v_base and lp["r2"].get(FRAGMENT) == latest_now
              and lp["r3"].get(FRAGMENT) == v_base,
              str({k: (v or {}).get(FRAGMENT) for k, v in lp.items()}) if traces else "trace 缺失")
        check("3b. 宿主户头同 span 关联(一条 trace 多 prompt 各自带版本)",
              lp["r1"].get("chat.answer_with_memory") is not None
              and lp["r1"].get("editing.jd_request_parse") is not None,
              str(lp["r1"])[:150])

        # ---- 4. 终态归位:复原文件→反向漂移报警→sync 对齐→删演练版本 ----
        restore_fragments_file()
        p = run_cli("--check", "--names", FRAGMENT)
        check("4a. 复原 Git 后 registry 反向漂移同样报警(UI 手改方向,判据无关)",
              p.returncode == 1 and f"[drift] {FRAGMENT}" in p.stdout,
              f"exit={p.returncode} | " + next((ln for ln in p.stdout.splitlines() if FRAGMENT in ln), ""))
        p = run_cli("--names", FRAGMENT)
        v_restore = int(load_fresh(FRAGMENT).version)
        if v_restore <= v_base or v_restore in drill_versions:
            raise RuntimeError(f"重同步版本 v{v_restore} 不像新登记(基线 v{v_base},已录 {drill_versions}),终止")
        drill_versions.append(v_restore)
        p2 = run_cli("--check")
        check("4b. 以 Git 为准重跑 sync → --check 终态绿(全量 %d 项)" % len(all_names),
              p.returncode == 0 and p2.returncode == 0 and "异常 0 个" in p2.stdout,
              p2.stdout.strip().splitlines()[-1])
        for v in (v_restore, latest_now):
            try:
                client.delete_prompt_version(FRAGMENT, v)
            except Exception as exc:
                print(f"  [warn] 删除演练版本 v{v} 失败: {exc}")
        gone = {}
        for v in (v_restore, latest_now):   # 删除必须可回读确认(软删对 API 即时隐身)
            try:
                client.get_prompt_version(FRAGMENT, v)
                gone[v] = False
            except Exception:
                gone[v] = True
        final_latest = int(load_fresh(FRAGMENT).version)
        loader.clear_prompt_cache()
        final = loader.load_prompt(FRAGMENT)
        with mlflow.start_span(name="p10-R4-terminal"):
            chat4, _ = render_hosts()
        check("4c. 演练版本删净(latest 指针回基线),@production 回基线,终态==Git",
              all(gone.values()) and final_latest == v_base and final.version == v_base
              and final.source != loader.SOURCE_FALLBACK and chat4 == chat1,
              f"删净确认 {gone};latest=v{final_latest} prod=v{final.version} sha={orig_sha[:12]}")

        # ---- 5. 常驻门在终态全绿 ----
        g1 = pytest_run(["tests/test_prompt_consistency.py", "-q", "--no-header"])
        g2 = pytest_run(["tests/test_prompt_t10_full_acceptance.py", "-q", "--no-header"])
        check("5a. 终态一致性测试绿", g1.returncode == 0,
              g1.stdout.strip().splitlines()[-1] if g1.stdout else f"exit={g1.returncode}")
        check("5b. 终态 T10 盘账门绿(名册/分组/白名单钉死 + @production 活体审计)",
              g2.returncode == 0 and "skipped" not in g2.stdout.splitlines()[-1],
              g2.stdout.strip().splitlines()[-1] if g2.stdout else f"exit={g2.returncode}")
    finally:
        try:
            restore_fragments_file()
        except Exception as exc:
            print(f"  [warn] 复原 {FRAGMENTS_FILE} 异常: {exc}")
        for v in drill_versions:
            try:
                client.delete_prompt_version(FRAGMENT, v)
            except Exception:
                pass  # 正常路径已删
        if v_base is not None:  # 异常路径可能停在"已晋升未回滚":别名复位到基线
            try:
                mlflow.genai.set_prompt_alias(FRAGMENT, "production", v_base)
            except Exception as exc:
                print(f"  [warn] @production 复位失败(需人工 set_prompt_alias {FRAGMENT} v{v_base}): {exc}")
        settings.MLFLOW_PROMPTS_ENABLED = env_enabled
        settings.MLFLOW_PROMPTS_GROUPS = env_groups
        settings.MLFLOW_PROMPTS_ALIAS = env_alias
        settings.MLFLOW_PROMPTS_CACHE_TTL_SECONDS = env_ttl
        loader.clear_prompt_cache()
        mlflow.flush_trace_async_logging(terminate=True)

    print(f"\nUI: {settings.MLFLOW_TRACKING_URI}")
    if FAILURES:
        print(f"FAILED {len(FAILURES)}: {FAILURES}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
