#!/usr/bin/env python3
"""wf3 漂移闸(Issue #55,设计 v2.2 §8 块3):旧文本 vs 新文本各过一遍 wf3,逐件出分数/档位漂移报告。

**只测不改**:本脚本把同一份简历的两版文本(旧 `text_utils` 提取 / 新 `app.extraction`
提取)分别送 Dify wf3(workflow_type=3,与
`ResumeEvaluationService._call_dify_evaluation` 同款入参 jianli/jobName +
默认评分模型文案 `_get_default_evaluation_model()`),对账逐件
Δ分数与 档位翻转(档位=总分对 60 线的 合格/不合格,同
`agent/chains/core._build_resume_screening_loop_summary(threshold=60)`)。

停线规则(§8 块3,Issue #55 原文,常量硬钉在本文件「停线阈值」节):
    |Δ均值| > 5 **或** 档位翻转率 > 2%  →  停线,报告交人工裁决;
    不许自动切换、不许自行放宽阈值;改这三行 = 改裁决,必须先回票拿结论。

选样(15–20 件,高险件优先:评分贴档位线 / 技能判定边缘 / 旧线空文本):
  * `build`   —— 金标准构造件(本轮 #55 用):wps_fragment 5 + encoding 6 +
                 docx 5 + corrupt 组 quality 件 2 = **18 件**;**构造样本,
                 非真实已评分简历**——M-2b 切换前必须 `from-db` 在真实库重跑。
  * `from-db` —— 真实库 `resume_evaluations`:按 |总分−60| 贴线升序取,
                 同档去重(取最新),下限 15 上限 20,不足即报错拒跑。
  * `run --selection FILE` —— 实跑双通道(每侧 1 次 wf3 + 瞬时失败重试 1 次);
                 `--dry-run` 只出计划不调外部服务。
前置闸:run 模式要求最近一次 `extraction_dual_run_*.json` 的 gate_pass=true
(§8 块2 先于 块3;`--force` 可越过但会写进报告)。

报告落 `evals/reports/`:markdown + CSV + JSON + 选样清单。构造样本报告零 PII;
`from-db` 模式只落 分数/文件名散列/岗位 级别的字段,简历正文只在运行时读库,
不写进仓内文件。

退出码:0=闸内(或 dry-run)｜1=停线/样本不足(交人工裁决)｜2=用法/前置错误。
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve()
BACKEND = HERE.parents[1]
DEFAULT_CASES_DIR = BACKEND / "evals" / "extraction_cases"
DEFAULT_OUT_DIR = BACKEND / "evals" / "reports"
DEFAULT_SELECTION = DEFAULT_OUT_DIR / "wf3_drift_selection_gold.json"

# ---------------------------------------------------------------- 停线阈值(硬钉)
# Issue #55 / 设计 v2.2 §8 块3 的裁决数字。改这三行 = 动验收裁决,
# 必须先回票 #55 拿用户结论;不接受命令行放宽。
STOP_MEAN_ABS_DELTA = 5.0        # |Δ均值| 上限(超过即停线)
STOP_TIER_FLIP_RATIO = 0.02      # 档位翻转率上限(分母=双通道均成功评分的成对件)
TIER_QUALIFIED_SCORE = 60.0      # 档位线:总分 ≥60 = 合格,否则 不合格(同产品链路阈值)

# 选样与执行纪律(非停线,但同样写死)
SELECT_MIN, SELECT_MAX = 15, 20          # Issue 原文「15–20 件」
NEAR_LINE_MARGIN = 10.0                  # from-db 贴线半径:|总分−60| ≤ 10 优先
PARSE_FAIL_REASON = "AI解析失败，给出默认评分"  # resume_evaluation_service 兜底哨兵
ARM_RETRIES = 1                          # 每侧调用的瞬时失败重试次数

# 必选技能 → 送评 jobName(构造样本用;生产链路 jobName=JD 在招岗位标题)
SKILL_ROLE_HINTS: List[Tuple[str, str]] = [
    ("大数据开发", "大数据开发工程师"),
    ("Spark", "大数据开发工程师"),
    ("Java", "Java后端开发工程师"),
    ("React", "前端开发工程师"),
    ("Golang", "Go后端开发工程师"),
]
DEFAULT_JOB_NAME = "软件工程师"


# ================================================================ 选样(纯函数)


def _skill_to_job_name(case: Dict[str, Any]) -> str:
    hits = case.get("expected_skill_hits") or {}
    trues = [n for n, v in hits.items() if v is True]
    for _kw, role in SKILL_ROLE_HINTS:
        for n in trues:
            if _kw.lower() in n.lower():
                return role
    return DEFAULT_JOB_NAME


def build_gold_selection(manifest: Dict[str, Any], cases_dir: Path) -> Dict[str, Any]:
    """金标准 18 件构造选样 + 每件入选理由(§8 块3「高风险件优先」的构造化)。"""
    items: List[Dict[str, Any]] = []
    for c in manifest["cases"]:
        grp, outcome = c["group"], c["expected"]["outcome"]
        if grp == "wps_fragment":
            reason = "WPS 碎空格翻转件:技能/学历行旧线被空白切碎,评分漂移风险最高"
        elif grp == "encoding":
            reason = "编码件:旧线空文本(硬杀区),救援侧新文本单独记账"
        elif grp == "docx":
            reason = "docx 基准件:两侧应近乎零漂移,作对照锚"
        elif grp == "corrupt" and outcome == "quality":
            reason = "假扩展名真档案:嗅探接管件,验证接管后评分不劣化"
        else:
            continue
        items.append({
            "case_id": c["id"],
            "case_file": c["file"],
            "declared_mime": c.get("declared_mime"),
            "job_name": _skill_to_job_name(c),
            "reason": reason,
            "group": grp,
        })
    if not (SELECT_MIN <= len(items) <= SELECT_MAX):
        raise ValueError(
            f"金标准构造选样 {len(items)} 件,越出 Issue #55 的 {SELECT_MIN}–{SELECT_MAX} 件窗口"
        )
    return {
        "kind": "wf3_drift_selection",
        "issue": "#55",
        "source": "gold",
        "generated_at": _now_iso(),
        "cases_dir": str(cases_dir),
        "disclaimer": (
            "构造样本(金标准 #49),非真实已评分简历;本轮为 Issue #55 交付, "
            "M-2b 切换前必须以 from-db 模式在真实库重跑本闸。"
        ),
        "items": items,
    }


def select_db_rows(rows: List[Dict[str, Any]],
                   margin: float = NEAR_LINE_MARGIN,
                   min_n: int = SELECT_MIN, max_n: int = SELECT_MAX) -> List[Dict[str, Any]]:
    """真实库选样(纯函数):贴线升序 → 同文件去重(最新) → 截断 max_n。

    rows: {id, original_filename, file_path, candidate_position, total_score,
           created_at}。无 file_path 者无法走新通道,直接出局。
    """
    usable = [r for r in rows if r.get("total_score") is not None and r.get("file_path")]
    usable.sort(key=lambda r: (r.get("created_at") or ""), reverse=True)
    seen: set = set()
    deduped: List[Dict[str, Any]] = []
    for r in usable:
        key = r["file_path"]
        if key in seen:
            continue
        seen.add(key)
        deduped.append(r)
    deduped.sort(key=lambda r: abs(float(r["total_score"]) - TIER_QUALIFIED_SCORE))
    near = [r for r in deduped if abs(float(r["total_score"]) - TIER_QUALIFIED_SCORE) <= margin]
    chosen = near[:max_n]
    if len(chosen) < min_n:
        raise ValueError(
            f"贴线(|总分−{TIER_QUALIFIED_SCORE:.0f}|≤{margin:g})可双跑样本仅 {len(chosen)} 件,"
            f"不足 {min_n} 件——扩大 margin 或补库后重跑,本闸拒绝降样本数放行"
        )
    out = []
    for r in chosen:
        d = abs(float(r["total_score"]) - TIER_QUALIFIED_SCORE)
        out.append({
            "case_id": f"db_{r['id']}",
            "row_id": str(r["id"]),
            "file_path": r["file_path"],
            "filename_redacted": _redact_filename(r.get("original_filename") or ""),
            "job_name": r.get("candidate_position") or "",
            "saved_score": float(r["total_score"]),
            "saved_margin": d,
            "reason": f"历史总分 {r['total_score']:g},距档位线 {d:.1f}(≤{margin:g} 贴线)",
        })
    return out


def _redact_filename(name: str) -> str:
    """真实库报告不落原始文件名(常含候选人姓名),留 扩展名+短哈希。"""
    import hashlib
    h = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
    ext = Path(name).suffix.lower() or "?"
    return f"resume_{h}{ext}"


# ================================================================ 双通道评分(纯计算)


def tier_of(score: Optional[float]) -> Optional[str]:
    if score is None:
        return None
    return "合格" if score >= TIER_QUALIFIED_SCORE else "不合格"


def is_parse_failed(ai: Any) -> bool:
    """_create_default_result 哨兵:兜底件总分钉死 60 恰压档位线,必须剔除出 Δ 统计。"""
    try:
        return any(getattr(m, "reason", "") == PARSE_FAIL_REASON
                   for m in (ai.evaluation_metrics or []))
    except Exception:  # noqa: BLE001
        return False


def classify_case(old_text: str, new_text: str, old_res: Dict, new_res: Dict,
                  old_score: Optional[float], new_score: Optional[float],
                  old_fail: Optional[str], new_fail: Optional[str]) -> Dict[str, Any]:
    """单件分类(纯函数):paired / rescue(旧空) / regress(旧有新不可评) / unscorable。"""
    old_ok = bool(old_text.strip()) and old_score is not None and old_fail is None
    new_ok = bool(new_text.strip()) and new_score is not None and new_fail is None
    if old_ok and new_ok:
        klass = "paired"
    elif not old_text.strip() and new_ok:
        klass = "rescue"
    elif old_text.strip() and (new_fail or not new_text.strip()):
        klass = "regress"
    else:
        klass = "unscorable"
    return {
        "class": klass,
        "old_score": old_score if old_ok else None,
        "new_score": new_score if new_ok else None,
        "old_error": old_fail,
        "new_error": new_fail,
        "old_parse_fail": old_res.get("parse_failed") if old_res else None,
        "new_parse_fail": new_res.get("parse_failed") if new_res else None,
    }


def compute_stats(cases: List[Dict[str, Any]]) -> Dict[str, Any]:
    """逐件记录 → 漂移统计(纯函数)。翻转率分母 = paired 且两侧均成功评分件数。"""
    paired = [c for c in cases if c.get("class") == "paired"
              and c.get("old_score") is not None and c.get("new_score") is not None]
    deltas = [c["new_score"] - c["old_score"] for c in paired]
    n = len(paired)
    mean_delta = sum(deltas) / n if n else None
    flips = [c for c in paired if tier_of(c["old_score"]) != tier_of(c["new_score"])]
    stats = {
        "n_total": len(cases),
        "n_paired": n,
        "n_rescue": sum(1 for c in cases if c.get("class") == "rescue"),
        "n_regress": sum(1 for c in cases if c.get("class") == "regress"),
        "n_unscorable": sum(1 for c in cases if c.get("class") == "unscorable"),
        "mean_delta": mean_delta,
        "mean_abs_delta": abs(mean_delta) if mean_delta is not None else None,
        "mean_abs_pointwise": (sum(abs(d) for d in deltas) / n) if n else None,
        "max_abs_delta": max((abs(d) for d in deltas), default=None),
        "n_flips": len(flips),
        "flip_ratio": (len(flips) / n) if n else None,
        "flipped_ids": [(c.get("case_id") or c["item"]["case_id"]) for c in flips],
    }
    return stats


def drift_verdict(stats: Dict[str, Any]) -> Tuple[str, List[str]]:
    """(裁决, 理由) —— 纯按硬钉阈值,不做任何自动处置(§8 块3)。"""
    reasons: List[str] = []
    if stats["n_paired"] == 0:
        return "INCONCLUSIVE", ["paired 成对样本为 0,漂移统计无从计算——不算通过,交人工裁决"]
    if stats["n_regress"] > 0:
        reasons.append(f"存在 {stats['n_regress']} 件旧线有正文而新通道评分失败(regress)")
    if stats["mean_abs_delta"] is not None and stats["mean_abs_delta"] > STOP_MEAN_ABS_DELTA:
        reasons.append(f"|Δ均值| {stats['mean_abs_delta']:.2f} > {STOP_MEAN_ABS_DELTA}")
    if stats["flip_ratio"] is not None and stats["flip_ratio"] > STOP_TIER_FLIP_RATIO:
        reasons.append(f"档位翻转率 {stats['flip_ratio']:.2%} > {STOP_TIER_FLIP_RATIO:.0%}"
                       f"(翻转件:{', '.join(stats['flipped_ids']) or '—'})")
    return ("STOP", reasons) if reasons else ("PASS", [])


# ================================================================ 实跑


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _load_edr():
    if str(BACKEND / "scripts") not in sys.path:
        sys.path.insert(0, str(BACKEND / "scripts"))
    import extraction_dual_run as edr  # noqa: E402
    return edr


def prep_texts(sel: Dict[str, Any], cases_dir: Path,
               db_contents: Dict[str, str]) -> List[Dict[str, Any]]:
    """跑前准备(同步):取两侧文本。gold 件现跑两侧提取器;db 件旧文本=库内
    resume_content(当年送评原文),新文本=对 file_path 现跑新包。"""
    edr = _load_edr()
    prepared = []
    for item in sel["items"]:
        if sel["source"] == "gold":
            path = (cases_dir / item["case_file"]).resolve()
            old = edr.run_old(path)   # 生产口径 MIME(get_file_mime_type),非 manifest declared_mime
            new = edr.run_new(path)
        else:
            from app.extraction import extract_bytes  # 惰性:build/dry 不依赖
            from app.extraction.errors import ExtractionError
            path = Path(item["file_path"])
            old_text = db_contents.get(item["row_id"], "")
            old = {"text": old_text, "chars": len(old_text.strip()), "error": None}
            if path.exists():
                try:
                    res = asyncio.run(extract_bytes(path.read_bytes(), filename=path.name))
                    new = {"raised": False, "error_type": None, "error_msg": None,
                           "quality": res.quality.value,
                           "pages": [(p.index, p.quality.value) for p in res.pages],
                           "text": res.text, "body_chars": sum(p.chars for p in res.pages)}
                except ExtractionError as e:
                    new = {"raised": True, "error_type": type(e).__name__, "error_msg": str(e),
                           "quality": None, "pages": [], "text": "", "body_chars": 0}
            else:
                new = {"raised": True, "error_type": "FILE_MISSING", "error_msg": str(path),
                       "quality": None, "pages": [], "text": "", "body_chars": 0}
        prepared.append({
            "item": item,
            "old_text": old["text"], "old_chars": old["chars"],
            "new_text": new.get("text") or "", "new_chars": new.get("body_chars", 0),
            "new_raised": bool(new.get("raised")), "new_error_type": new.get("error_type"),
        })
    return prepared


async def call_arm(dify: Any, svc: Any, prompt: str, job_name: str, text: str,
                   sem: asyncio.Semaphore) -> Dict[str, Any]:
    """一侧 wf3:call_workflow_sync(workflow_type=3) → _parse_ai_response。
    与产品 _call_dify_evaluation 同款入参;瞬时异常重试 ARM_RETRIES 次。"""
    last_err: Optional[str] = None
    async with sem:
        for _attempt in range(ARM_RETRIES + 1):
            try:
                resp = await dify.call_workflow_sync(
                    workflow_type=3,
                    query=prompt,
                    additional_inputs={"jianli": text, "jobName": job_name},
                )
                ai = svc._parse_ai_response(resp)
                pf = is_parse_failed(ai)
                return {"ok": True, "score": float(ai.total_score),
                        "parse_failed": pf, "error": None}
            except Exception as exc:  # noqa: BLE001 —— 闸脚本必须把任何异常记账而非中断全场
                last_err = f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(1.0)
    return {"ok": False, "score": None, "parse_failed": False, "error": last_err}


def run_live(prepared: List[Dict[str, Any]], concurrency: int) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    """双通道实跑(wf3 各 1 次/侧)。返回逐件记录 + 元信息(prompt 出处等)。"""
    from app.services.dify_service import DifyService
    from app.services.resume_evaluation_service import ResumeEvaluationService
    from app.prompts.catalog import RESUME_EVALUATE_MODEL
    from app.prompts.loader import load_prompt  # 出处报告用;实际 query 走产品方法

    svc = ResumeEvaluationService.__new__(ResumeEvaluationService)  # 无状态借用解析/模型方法
    prompt = svc._get_default_evaluation_model()
    dify = DifyService()
    meta = {"prompt_name": getattr(RESUME_EVALUATE_MODEL, "name", str(RESUME_EVALUATE_MODEL)),
            "prompt_chars": len(prompt)}
    try:
        rp = load_prompt(RESUME_EVALUATE_MODEL)
        meta["prompt_source"] = getattr(rp, "source", "unknown")
    except Exception as exc:  # noqa: BLE001
        meta["prompt_source"] = f"unknown({exc})"

    sem = asyncio.Semaphore(concurrency)

    async def _one(rec: Dict[str, Any]) -> None:
        item = rec["item"]
        jn = item.get("job_name") or DEFAULT_JOB_NAME
        old_res = new_res = None
        if rec["old_chars"] > 0:
            old_res = await call_arm(dify, svc, prompt, jn, rec["old_text"], sem)
        if rec["new_chars"] > 0 and not rec["new_raised"]:
            new_res = await call_arm(dify, svc, prompt, jn, rec["new_text"], sem)
        cls = classify_case(
            rec["old_text"], rec["new_text"],
            old_res or {}, new_res or {},
            (old_res or {}).get("score"), (new_res or {}).get("score"),
            (old_res or {}).get("error"), (new_res or {}).get("error"),
        )
        # 哨兵件:评分"成功"但实为兜底 60——等同失败,踢出 paired
        if cls.get("old_parse_fail") or cls.get("new_parse_fail"):
            cls["class"] = "unscorable"
        rec.update(cls)
        rec["job_name"] = jn

    async def _all() -> None:
        await asyncio.gather(*(_one(r) for r in prepared))

    asyncio.run(_all())
    return prepared, meta


def fetch_db_contents(row_ids: List[str]) -> Dict[str, str]:
    """from-db 运行时读库取当年送评 resume_content(不落盘,零 PII 出仓)。"""
    from sqlalchemy import text as sql_text
    from sqlalchemy.ext.asyncio import create_async_engine
    from app.core.config import settings

    url = settings.DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)

    async def _q() -> Dict[str, str]:
        eng = create_async_engine(url)
        try:
            async with eng.connect() as conn:
                res = await conn.execute(
                    sql_text("SELECT id, resume_content FROM resume_evaluations "
                             "WHERE id = ANY(CAST(:ids AS uuid[]))"),
                    {"ids": row_ids},
                )
                return {str(r.id): (r.resume_content or "") for r in res}
        finally:
            await eng.dispose()

    return asyncio.run(_q())


def fetch_db_rows() -> List[Dict[str, Any]]:
    from sqlalchemy import text as sql_text
    from sqlalchemy.ext.asyncio import create_async_engine
    from app.core.config import settings

    url = settings.DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)
    sql = ("SELECT id, original_filename, file_path, candidate_position, total_score, created_at "
           "FROM resume_evaluations WHERE total_score IS NOT NULL AND file_path IS NOT NULL "
           "ORDER BY created_at DESC LIMIT 500")

    async def _q() -> List[Dict[str, Any]]:
        eng = create_async_engine(url)
        try:
            async with eng.connect() as conn:
                res = await conn.execute(sql_text(sql))
                return [dict(r._mapping) for r in res]
        finally:
            await eng.dispose()

    return asyncio.run(_q())


# ================================================================ 报告


def check_dual_run_prereq(out_dir: Path) -> Tuple[bool, str]:
    """§8 块2 先于 块3:最近一次双跑 JSON 必须 gate_pass。"""
    latest = sorted(out_dir.glob("extraction_dual_run_*.json"))
    if not latest:
        return False, f"未找到 {out_dir}/extraction_dual_run_*.json —— 先跑 extraction_dual_run.py"
    data = json.loads(latest[-1].read_text(encoding="utf-8"))
    ok = bool(data.get("aggregate", {}).get("gate_pass"))
    return ok, f"{latest[-1].name} gate_pass={ok}"


def render_markdown(sel: Dict[str, Any], cases: List[Dict[str, Any]],
                    stats: Dict[str, Any], verdict: Tuple[str, List[str]],
                    meta: Dict[str, Any]) -> str:
    v, reasons = verdict
    icon = {"PASS": "✅", "STOP": "🛑", "INCONCLUSIVE": "⚠️", "DRY_RUN": "🧪"}[v]
    md = [f"# wf3 漂移闸报告(Issue #55 · 设计 v2.2 §8 块3)", ""]
    md += [
        f"- 生成时间:{meta['generated_at']};来源:{sel['source']} 选样 {len(sel['items'])} 件;"
        f"并发 {meta.get('concurrency', '—')};dry-run:{meta.get('dry_run', False)}",
        f"- 送评模型:prompt `{meta.get('prompt_name', '?')}`(source={meta.get('prompt_source', '?')},"
        f"{meta.get('prompt_chars', '?')} 字符)——与产品 `_get_default_evaluation_model()` 同源",
        f"- 选样清单:{meta.get('selection_path', '?')}",
        f"- 前置闸(双跑 #55-块2):{meta.get('prereq', '未核')}",
        "",
        "> **构造样本声明**:" + sel.get("disclaimer", "(db 模式:真实库贴线件,报告已脱敏文件名)"),
        "",
        "## 停线阈值(硬钉在 `scripts/wf3_drift_gate.py`,改阈值须回票裁决)",
        "",
        "| 停线项 | 阈值 | 实测 | 判定 |",
        "|---|---|---|---|",
        f"| \\|Δ均值\\| | ≤ {STOP_MEAN_ABS_DELTA} | "
        + (f"{stats['mean_abs_delta']:.3f}" if stats["mean_abs_delta"] is not None else "—")
        + f" | {'🛑 停线' if v == 'STOP' and any('Δ均值' in r for r in reasons) else '✅'} |",
        f"| 档位翻转率(分母=paired {stats['n_paired']}) | ≤ {STOP_TIER_FLIP_RATIO:.0%} | "
        + (f"{stats['flip_ratio']:.2%}({stats['n_flips']} 件)" if stats["flip_ratio"] is not None else "—")
        + f" | {'🛑 停线' if any('翻转率' in r for r in reasons) else '✅'} |",
        f"| 档位线 | {TIER_QUALIFIED_SCORE:.0f} 分(合格/不合格) | — | 同产品链路 core.py 阈值 |",
        "",
        "## 汇总",
        "",
        f"- 成对计分(paired)**{stats['n_paired']}** 件;救援(rescue,旧线空文本,仅新侧计分)"
        f"**{stats['n_rescue']}** 件;回退(regress,旧有新不可评)**{stats['n_regress']}** 件;"
        f"不可评/哨兵剔除 **{stats['n_unscorable']}** 件;",
        f"- Δ均值 {('%+.3f' % stats['mean_delta']) if stats['mean_delta'] is not None else '—'};"
        f"平均单件 |Δ| {('%.3f' % stats['mean_abs_pointwise']) if stats['mean_abs_pointwise'] is not None else '—'};"
        f"最大单件 |Δ| {('%.1f' % stats['max_abs_delta']) if stats['max_abs_delta'] is not None else '—'};",
        f"- 档位翻转:{stats['n_flips']} 件{(':' + ', '.join(stats['flipped_ids'])) if stats['flipped_ids'] else ''};",
        "- 噪声声明:LLM 评分非严格确定,本轮每侧单测;裁决贴线时回票前可重跑本脚本"
        "多轮对照(重跑只加证据,不改硬钉阈值)。",
        "",
        "## 逐件明细",
        "",
        "| 件 | 类 | jobName | 旧字数 | 新字数 | 旧分 | 新分 | Δ | 旧档 | 新档 | 翻转 | 备注 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for c in cases:
        delta = (c["new_score"] - c["old_score"]) if (c.get("class") == "paired"
                 and c.get("old_score") is not None and c.get("new_score") is not None) else None
        note = c.get("new_error") or c.get("old_error") or ""
        if c.get("class") == "rescue":
            note = "旧线空文本(救援件,新侧分仅参考不进 Δ)"
        elif c.get("class") == "regress":
            note = "🛑 旧线可评而新通道不可评"
        elif c.get("class") == "unscorable":
            if c.get("old_parse_fail") or c.get("new_parse_fail"):
                side = "旧" if c.get("old_parse_fail") else "新"
                note = (f"🛡️ 哨兵剔除:{side}侧 wf3 解析失败给出默认 60(非真评分),"
                        "恰压档位线会污染 Δ/翻转,按 §8 块3 纪律不计入")
            elif c.get("new_error"):
                note = f"新通道不可评:{c['new_error']}"
            else:
                note = "两侧皆无正文(空档),无从评分"
        flip = "🔀" if (c.get("class") == "paired"
                        and tier_of(c.get("old_score")) != tier_of(c.get("new_score"))) else ""
        md.append(
            f"| {c['item']['case_id']} | {c.get('class', '—')} | {c.get('job_name', '')} | "
            f"{c['old_chars']} | {c['new_chars']} | "
            f"{('%.1f' % c['old_score']) if c.get('old_score') is not None else '—'} | "
            f"{('%.1f' % c['new_score']) if c.get('new_score') is not None else '—'} | "
            f"{('%+.1f' % delta) if delta is not None else '—'} | "
            f"{tier_of(c.get('old_score')) or '—'} | {tier_of(c.get('new_score')) or '—'} | {flip} | {note} |"
        )
    md += ["", "## 入选理由(选样依据,Issue #55 AC)", ""]
    for c in cases:
        it = c["item"]
        md.append(f"- **{it['case_id']}**({it.get('group', it.get('row_id', 'db'))}):{it.get('reason', '')}")
    md += ["", "## 结论", ""]
    if v == "PASS":
        md.append(f"{icon} **漂移闸内:{'、'.join(reasons) or '双停线项均未触线'}** → 本闸放行;"
                  "「放行 M-2b」最终结论连同双跑数字回票 #55 评论,由用户裁定。")
    elif v == "DRY_RUN":
        md.append(f"{icon} dry-run:仅列出计划送评 {len(cases)} 件 ×2 通道,未调外部服务。")
    else:
        md.append(f"{icon} **{'停线' if v == 'STOP' else '不可判'}——不自动切换、不放宽阈值**;"
                  f"理由:{'; '.join(reasons)}。报告交用户人工裁决(Issue #55 停线规则)。")
    return "\n".join(md) + "\n"


def render_csv(cases: List[Dict[str, Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["case_id", "class", "job_name", "old_chars", "new_chars",
                "old_score", "new_score", "delta", "old_tier", "new_tier",
                "tier_flip", "old_parse_fail", "new_parse_fail", "old_error", "new_error"])
    for c in cases:
        flip = c.get("class") == "paired" and tier_of(c.get("old_score")) != tier_of(c.get("new_score"))
        delta = (c["new_score"] - c["old_score"]) if (c.get("class") == "paired"
                 and c.get("old_score") is not None and c.get("new_score") is not None) else ""
        w.writerow([c["item"]["case_id"], c.get("class"), c.get("job_name", ""),
                    c["old_chars"], c["new_chars"],
                    c.get("old_score", ""), c.get("new_score", ""), delta,
                    tier_of(c.get("old_score")) or "", tier_of(c.get("new_score")) or "",
                    int(bool(flip)), int(bool(c.get("old_parse_fail"))),
                    int(bool(c.get("new_parse_fail"))),
                    c.get("old_error") or "", c.get("new_error") or ""])
    return buf.getvalue()


# ================================================================ CLI


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="wf3 漂移闸(Issue #55 §8 块3)")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="从金标准构造 18 件选样(写 selection JSON,不调外部服务)")
    b.add_argument("--cases-dir", type=Path, default=DEFAULT_CASES_DIR)
    b.add_argument("--out", type=Path, default=DEFAULT_SELECTION)

    d = sub.add_parser("from-db", help="从真实库选贴线已评分件(预发重跑用;本地 0 行会报错)")
    d.add_argument("--margin", type=float, default=NEAR_LINE_MARGIN)
    d.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR / "wf3_drift_selection_db.json")

    r = sub.add_parser("run", help="按选样实跑双通道")
    r.add_argument("--selection", type=Path, default=DEFAULT_SELECTION)
    r.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    r.add_argument("--concurrency", type=int, default=3)
    r.add_argument("--dry-run", action="store_true", help="只准备文本与计划,不调 Dify")
    r.add_argument("--replay", type=Path, default=None,
                   help="从既有结果 JSON 重渲染报告(不调 Dify,冻结原数字;供报告格式微调)")
    r.add_argument("--force", action="store_true", help="越过双跑前置闸(写进报告)")
    r.add_argument("--stamp", default=None)
    return p.parse_args(argv)


def replay_results(path: Path) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any], Dict[str, Any]]:
    """从 run 落的 JSON 重建 (sel, cases, stats, meta),供 --replay 重渲染报告。

    冻结的是当时实测的分数,不重调 Dify——LLM 非确定性,重跑会得到不同数字;
    报告微调(措辞/列)不应改写实测。
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    sel_path = Path(data["meta"]["selection_path"])
    sel = json.loads(sel_path.read_text(encoding="utf-8"))
    items_by_id = {it["case_id"]: it for it in sel["items"]}
    cases: List[Dict[str, Any]] = []
    for c in data["cases"]:
        cid = c.get("case_id") or ""
        it = items_by_id.get(cid, {"case_id": cid})
        rec = dict(c)
        rec["item"] = it
        cases.append(rec)
    return sel, cases, data["stats"], data["meta"]


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if str(BACKEND) not in sys.path:
        sys.path.insert(0, str(BACKEND))

    if args.cmd == "build":
        manifest = json.loads((args.cases_dir / "extraction_cases.json").read_text(encoding="utf-8"))
        try:
            sel = build_gold_selection(manifest, args.cases_dir.resolve())
        except ValueError as e:
            print(f"选样失败:{e}", file=sys.stderr)
            return 2
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(sel, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"选样 {len(sel['items'])} 件 → {args.out}")
        return 0

    if args.cmd == "from-db":
        try:
            items = select_db_rows(fetch_db_rows(), margin=args.margin)
        except Exception as e:  # noqa: BLE001
            print(f"库选样失败:{e}", file=sys.stderr)
            return 2
        sel = {"kind": "wf3_drift_selection", "issue": "#55", "source": "db",
               "generated_at": _now_iso(), "disclaimer": "", "items": items}
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(sel, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"库选样 {len(items)} 件 → {args.out}")
        return 0

    # run
    if not args.selection.exists():
        print(f"选样文件不存在:{args.selection}(先 build)", file=sys.stderr)
        return 2
    sel = json.loads(args.selection.read_text(encoding="utf-8"))
    cases_dir = Path(sel.get("cases_dir") or DEFAULT_CASES_DIR)

    ok, prereq = check_dual_run_prereq(DEFAULT_OUT_DIR)  # 双跑产物固定落 evals/reports,与本次 out-dir 解耦
    if not ok and not args.force:
        print(f"双跑前置闸未过:{prereq}——先修块2 或 --force(会写进报告)", file=sys.stderr)
        return 2

    if args.replay:
        # 冻结实测数字重渲染:从既有结果 JSON 复原 sel/cases/stats,不重调 Dify。
        sel, prepared, stats, meta = replay_results(args.replay)
        meta["prereq"] = prereq + ("(已 --force 越过)" if not ok else "")
        meta["replayed_from"] = str(args.replay)
        verdict = drift_verdict(stats)
    else:
        return _do_run(args, sel, prereq, ok)
    return _emit(args, sel, prepared, stats, verdict, meta)


def _do_run(args, sel, prereq, ok):
    cases_dir = Path(sel.get("cases_dir") or DEFAULT_CASES_DIR)
    db_contents: Dict[str, str] = {}
    if sel["source"] == "db":
        db_contents = fetch_db_contents([i["row_id"] for i in sel["items"]])

    prepared = prep_texts(sel, cases_dir, db_contents)
    meta = {
        "generated_at": _now_iso(),
        "selection_path": str(args.selection),
        "prereq": prereq + ("(已 --force 越过)" if not ok else ""),
        "concurrency": args.concurrency,
        "dry_run": args.dry_run,
    }
    if args.dry_run:
        for rec in prepared:
            rec.update({"class": ("paired" if rec["old_chars"] > 0 and rec["new_chars"] > 0
                                  else ("rescue" if rec["new_chars"] > 0 else "unscorable")),
                        "old_score": None, "new_score": None,
                        "old_error": None, "new_error": None,
                        "job_name": rec["item"].get("job_name") or DEFAULT_JOB_NAME})
        stats = compute_stats(prepared)
        stats.update({"mean_delta": None, "mean_abs_delta": None, "mean_abs_pointwise": None,
                      "max_abs_delta": None, "n_flips": 0, "flip_ratio": None,
                      "flipped_ids": []})
        verdict = ("DRY_RUN", [])
        meta["planned_calls"] = sum((rec["old_chars"] > 0) + (rec["new_chars"] > 0 and not rec["new_raised"])
                                    for rec in prepared)
    else:
        prepared, run_meta = run_live(prepared, args.concurrency)
        meta.update(run_meta)
        stats = compute_stats(prepared)
        verdict = drift_verdict(stats)

    return _emit(args, sel, prepared, stats, verdict, meta)


def _emit(args, sel, cases, stats, verdict, meta) -> int:
    """三路(live/dry/replay)统一落盘 + 控制台摘要,返回退出码。"""
    args.out_dir.mkdir(parents=True, exist_ok=True)
    stamp = args.stamp or time.strftime("%Y%m%d_%H%M%S")
    base = args.out_dir / f"wf3_drift_{stamp}"
    (base.with_suffix(".md")).write_text(render_markdown(sel, cases, stats, verdict, meta), encoding="utf-8")
    (base.with_name(base.name + ".csv")).write_text(render_csv(cases), encoding="utf-8-sig")
    (base.with_name(base.name + ".json")).write_text(json.dumps(
        {"kind": "wf3_drift", "issue": "#55", "meta": meta,
         "thresholds": {"stop_mean_abs_delta": STOP_MEAN_ABS_DELTA,
                        "stop_tier_flip_ratio": STOP_TIER_FLIP_RATIO,
                        "tier_qualified_score": TIER_QUALIFIED_SCORE},
         "selection": {"source": sel["source"], "n_items": len(sel["items"])},
         "stats": stats, "verdict": verdict[0], "verdict_reasons": verdict[1],
         "cases": [{k: v for k, v in c.items() if k != "item"} | {"case_id": c["item"]["case_id"]}
                   for c in cases]},
        ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"裁决 {verdict[0]}:{'; '.join(verdict[1]) or '阈值内'}")
    print(f"paired {stats['n_paired']}｜rescue {stats['n_rescue']}｜regress {stats['n_regress']}"
          f"｜|Δ均值| {stats['mean_abs_delta'] if stats['mean_abs_delta'] is not None else '—'}"
          f"｜翻转 {stats['n_flips']}")
    print(f"报告:{base}.md / .csv / .json")
    if verdict[0] == "DRY_RUN":
        print(f"(dry-run 计划调用 wf3 共 {meta.get('planned_calls', '?')} 次)")
        return 0
    return 0 if verdict[0] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
