#!/usr/bin/env python3
"""同步 CLI:把 backend/app/prompts/ 事实源幂等注册进 MLflow Prompt Registry(ADR 0001)。

用法(在 backend/ 目录下):
    python scripts/sync_prompts.py                    # 全量同步 catalog
    python scripts/sync_prompts.py --dry-run          # 只看计划,不写 registry
    python scripts/sync_prompts.py --check            # 只体检漂移,不写(异常退出 1)
    python scripts/sync_prompts.py --names global.system
    python scripts/sync_prompts.py --uri http://127.0.0.1:5000

语义:
- 内容未变 → 跳过,不产生新版本(幂等,重复跑安全);
- 内容有变/首次 → 注册新版本,tag 自动带 git_sha/git_author/content_sha;
- 只注册不晋升:@production 由人工评估确认后移动,见 docs/runbook-mlflow.md;
- registry 不可达 → 报错退出 1(sync 是发布动作,失败必须显性,与运行时回退纪律相反);
- --check 与 pytest 一致性测试共用同一漂移实现(app.prompts.sync.check_drift),
  事实源改动未 sync 时退出 1,sync 后转 0。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")


def _check(names: "list[str] | None", uri: "str | None") -> int:
    """漂移体检:run_check(=一致性测试同一实现)逐名字打印判定,有异常退出 1。"""
    from app.prompts.sync import (
        STATUS_DRIFTED,
        STATUS_IN_SYNC,
        STATUS_MISSING,
        drift_reason,
        run_check,
    )

    # 标记词从 STATUS_* 常量派生:sync.py 改状态字符串时这里不会悄悄失配
    marks = {STATUS_IN_SYNC: "ok", STATUS_DRIFTED: "drift", STATUS_MISSING: "missing"}

    try:
        findings = run_check(names=names, tracking_uri=uri)
    except Exception as exc:
        print(f"[FAIL] check 未完成: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    offenders = 0
    for f in findings:
        print(f"[{marks[f.status]}] {drift_reason(f)}")
        if f.status != STATUS_IN_SYNC:
            offenders += 1
    print(f"体检: {len(findings)} 项,异常 {offenders} 个"
          + ("" if not offenders else ";修复:python scripts/sync_prompts.py"))
    return 1 if offenders else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Git 事实源 → MLflow Prompt Registry 幂等同步")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划,不注册新版本")
    parser.add_argument("--check", action="store_true", help="只体检漂移,不写 registry(与一致性测试共用判定;异常退出 1)")
    parser.add_argument("--names", type=str, default="", help="逗号分隔,仅同步这些名字(默认全量 catalog)")
    parser.add_argument("--uri", type=str, default=None, help="tracking URI(默认 settings.MLFLOW_TRACKING_URI)")
    args = parser.parse_args(argv)

    from app.prompts.sync import run_sync

    names = [n.strip() for n in args.names.split(",") if n.strip()] or None
    if args.check:
        return _check(names, args.uri)
    try:
        actions = run_sync(names=names, dry_run=args.dry_run, tracking_uri=args.uri)
    except Exception as exc:
        print(f"[FAIL] sync 未完成: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    prefix = "[dry-run] " if args.dry_run else ""
    registered = 0
    for a in actions:
        mark = "+" if a.action == "register" else "="
        version = f"v{a.version}" if a.version is not None else "v?"
        print(f"{prefix}[{mark}] {a.name:<28} {version:<6} {a.action:<8} {a.reason}")
        if a.action == "register":
            registered += 1
    print(f"{prefix}完成: {len(actions)} 项,新版本 {registered} 个"
          + ("" if not registered or args.dry_run else ";@production 晋升见 runbook"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
