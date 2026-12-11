#!/usr/bin/env python3
"""同步 CLI:把 backend/app/prompts/ 事实源幂等注册进 Langfuse Prompt Registry(ADR 0001/0004)。

用法(在 backend/ 目录下):
    python scripts/sync_prompts.py                    # 全量同步 catalog
    python scripts/sync_prompts.py --dry-run          # 只看计划,不写 registry
    python scripts/sync_prompts.py --check            # 只体检漂移,不写(异常退出 1)
    python scripts/sync_prompts.py --names global.system
    python scripts/sync_prompts.py --promote --names global.system   # 晋升最新版
    python scripts/sync_prompts.py --promote --names global.system --version 1  # 回滚

语义:
- 幂等 = 与 registry **最新版**内容比对:未变 → 跳过;有变/首次 → create_prompt
  出新版本(平台自增),labels 带 synced-from-git,tags 带分组 + git_sha/content_sha;
- sync 不自动晋升:人工评估确认后跑 --promote 把 production label 移到目标版本
  (回滚 = --version 指旧版);晋升纪律与 runbook 见 docs/runbook-mlflow.md
  (Langfuse 化更新在 PR-3);
- registry 不可达 → 报错退出 1(sync/promote 是发布动作,失败必须显性,
  与运行时回退纪律相反);
- --check 与 pytest 一致性测试共用同一漂移实现(app.prompts.sync.check_drift),
  事实源改动未 sync 时退出 1,sync 后转 0。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))


def _check(names: "list[str] | None") -> int:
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
        findings = run_check(names=names)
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


def _promote(names: "list[str] | None", label: str, version: "int | None", dry_run: bool) -> int:
    """晋升/回滚:run_promote 逐名字移动 label,输出前后 label 供审计。"""
    from app.prompts.sync import run_promote

    try:
        actions = run_promote(names=names, label=label, version=version, dry_run=dry_run)
    except Exception as exc:
        print(f"[FAIL] promote 未完成: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    prefix = "[dry-run] " if dry_run else ""
    moved = 0
    for a in actions:
        mark = "~" if a.changed else "="
        if a.changed and not dry_run:
            moved += 1
        print(f"{prefix}[{mark}] {a.name:<28} v{a.version:<4} @{a.label:<12} "
              f"{a.labels_before} → {a.labels_after}  {a.reason}")
    print(f"{prefix}完成: {len(actions)} 项,label 移动 {moved} 个"
          + ("(dry-run 未写)" if dry_run else ""))
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Git 事实源 → Langfuse Prompt Registry 幂等同步")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划,不写 registry")
    parser.add_argument("--check", action="store_true", help="只体检漂移,不写 registry(与一致性测试共用判定;异常退出 1)")
    parser.add_argument("--promote", action="store_true", help="把 label 移到目标版本(晋升/回滚),需人工评估确认后执行")
    parser.add_argument("--label", type=str, default=None, help="晋升目标 label(默认 settings.LANGFUSE_PROMPTS_LABEL)")
    parser.add_argument("--version", type=int, default=None, help="配合 --promote:移到指定版本号(回滚);默认移最新版")
    parser.add_argument("--names", type=str, default="", help="逗号分隔,仅操作这些名字(默认全量 catalog)")
    args = parser.parse_args(argv)

    names = [n.strip() for n in args.names.split(",") if n.strip()] or None
    if args.check:
        return _check(names)

    if args.promote:
        if args.label is None:
            from app.core.config import settings

            args.label = settings.LANGFUSE_PROMPTS_LABEL
        return _promote(names, args.label, args.version, args.dry_run)

    from app.prompts.sync import run_sync

    try:
        actions = run_sync(names=names, dry_run=args.dry_run)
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
          + ("" if not registered or args.dry_run else ";@production 晋升:--promote(人工确认后)"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
