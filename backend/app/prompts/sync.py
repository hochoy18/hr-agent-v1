"""同步引擎(ADR 0001):把 Git 事实源幂等注册进 MLflow Prompt Registry。

- 幂等判据 = 模板内容 hash(``content_sha``):与 registry 最新版一致则跳过,不产生新版本;
- 新版本自动带 git 归属 tag(sha/author/message)+ content_sha + source_path,
  供 UI 回溯每次文案改动的来源;
- 单向:Git → registry。不做晋升——@production 由人工在评估确认后移动(ADR 0001);
- 失联/异常**抛错**:sync 是手动发布动作,失败必须显性(与运行时加载器的
  "回退不阻断"纪律相反,勿混淆)。

分层:``template_sha256``/``plan_sync`` 是纯函数(接缝 ① 单测对象,不碰 mlflow);
``run_sync`` 才绑真实 registry 与 git,由 scripts/sync_prompts.py 调用。
"""
from __future__ import annotations

import hashlib
import json
import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

logger = logging.getLogger(__name__)

BACKEND_ROOT = Path(__file__).resolve().parents[2]

ACTION_REGISTER = "register"
ACTION_SKIP = "skip"


@dataclass(frozen=True)
class RegistryLatest:
    """registry 中该名字的当前状态(None 表示未注册)。"""

    version: int
    template: Any


@dataclass
class SyncAction:
    name: str
    action: str  # ACTION_REGISTER / ACTION_SKIP
    version: Optional[int] = None  # register: 新版本号;skip: 当前版本
    reason: str = ""


@dataclass(frozen=True)
class GitInfo:
    """事实源文件的 git 归属;取不到时整体退化为 unknown(sync 不因 git 环境失败)。"""

    sha: str = "unknown"
    author: str = "unknown"
    message: str = "unknown"


def template_sha256(template: Any) -> str:
    """模板内容 hash。canonical JSON(键排序、无空白)保证 dict 键序/等价结构不产生假漂移。"""
    canonical = json.dumps(template, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_tags(spec: Any, git_info: GitInfo) -> Dict[str, str]:
    """版本 tag:内容 hash + git 归属 + 事实源文件路径。"""
    return {
        "content_sha": template_sha256(spec.template),
        "git_sha": git_info.sha,
        "git_author": git_info.author,
        "git_message": git_info.message,
        "source_path": spec.source_path,
    }


def plan_sync(
    catalog: Mapping[str, Any],
    latest: Mapping[str, Optional[RegistryLatest]],
) -> List[SyncAction]:
    """纯决策:每个 catalog 条目对比 registry 最新版,内容一致则 skip。

    ``latest[name]`` 为 None 表示 registry 无此名。比较用模板 canonical hash,
    与 tag 里的 content_sha 同判据(双保险:即使 tag 缺失/被人改乱,内容不等仍会注册)。
    """
    actions: List[SyncAction] = []
    for name in sorted(catalog):
        spec = catalog[name]
        sha = template_sha256(spec.template)
        cur = latest.get(name)
        if cur is None:
            actions.append(SyncAction(name, ACTION_REGISTER, reason=f"新注册(content_sha={sha[:12]})"))
        elif template_sha256(cur.template) == sha:
            actions.append(SyncAction(name, ACTION_SKIP, version=cur.version, reason=f"内容未变,幂等跳过(v{cur.version})"))
        else:
            actions.append(SyncAction(name, ACTION_REGISTER, reason=f"内容有漂移(v{cur.version} → 新版本,sha {sha[:12]})"))
    return actions


def git_info_for(source_path: str) -> GitInfo:
    """最后一次改动该事实源文件的 commit(sha/author/message)。

    文件未提交(新文件)时退回仓库 HEAD,并在 message 中注明——tag 里宁可标
    注"uncommitted"也不要静默 unknown。任何 git 环境异常只降为 unknown。
    """
    try:
        out = subprocess.run(
            ["git", "log", "-1", "--format=%H%n%an%n%s", "--", source_path],
            cwd=BACKEND_ROOT, capture_output=True, text=True, timeout=10,
        )
        if out.returncode != 0:
            raise RuntimeError(out.stderr.strip() or "git log 失败")
        raw = out.stdout.strip()
        if raw:
            parts = raw.splitlines()
            return GitInfo(parts[0], parts[1], "\n".join(parts[2:]))
        # 文件尚未提交:退到仓库 HEAD 并在 message 标注,tag 宁可显性也不静默 unknown
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=BACKEND_ROOT, capture_output=True, text=True, timeout=10
        ).stdout.strip()
        return GitInfo(head or "unknown", "unknown", "事实源文件尚未提交(uncommitted)")
    except Exception as exc:
        logger.warning("取 git 归属失败(%s): %s", source_path, exc)
        return GitInfo()


_NOT_FOUND_CODES = ("RESOURCE_DOES_NOT_EXIST", "RESOURCE_DOES_NOT_FOUND")


def _is_not_found(exc: Exception) -> bool:
    """mlflow 对"prompt 名不存在"的结构化判定(实测 3.18 用 DOES_NOT_EXIST);
    不识别的异常宁可上抛(失联要炸)。"""
    return getattr(exc, "error_code", None) in _NOT_FOUND_CODES


def run_sync(
    names: Optional[Iterable[str]] = None,
    dry_run: bool = False,
    tracking_uri: Optional[str] = None,
) -> List[SyncAction]:
    """对真实 registry 执行同步,返回动作清单(供 CLI 打印/审计)。

    sync 是手动发布动作:registry 不可达直接抛错,让操作者知道发布没发生。
    """
    import mlflow.genai
    from app.core.config import settings
    from app.prompts.catalog import PROMPTS

    targets = PROMPTS
    if names is not None:
        wanted = list(names)
        unknown = [n for n in wanted if n not in targets]
        if unknown:
            raise KeyError(f"名字未在 catalog 登记: {unknown}")
        targets = {n: targets[n] for n in wanted}

    mlflow.set_tracking_uri(tracking_uri or settings.MLFLOW_TRACKING_URI)
    # register_prompt 会把名字追加进 tag `_mlflow_experiment_ids`(UI 的实验×prompt 关联视图);
    # 不显式 set_experiment 会落进 Default(0),污染默认实验。关联到业务主实验。
    mlflow.set_experiment(settings.MLFLOW_EXPERIMENT_NAME)

    latest: Dict[str, Optional[RegistryLatest]] = {}
    for name in sorted(targets):
        try:
            pv = mlflow.genai.load_prompt(name)  # 不带版本 → 最新版
            latest[name] = None if pv is None else RegistryLatest(version=int(pv.version), template=pv.template)
        except Exception as exc:
            if not _is_not_found(exc):
                raise
            latest[name] = None

    actions = plan_sync(targets, latest)
    if dry_run:
        return actions

    for action in actions:
        if action.action != ACTION_REGISTER:
            continue
        spec = targets[action.name]
        git_info = git_info_for(spec.source_path)
        tags = build_tags(spec, git_info)
        commit_message = f"sync from git {git_info.sha[:8]}: {git_info.message}"[:500]
        pv = mlflow.genai.register_prompt(
            name=action.name, template=spec.template,
            commit_message=commit_message, tags=tags,
        )
        action.version = int(pv.version)
        logger.info("已注册 %s v%s (git_sha=%s)", action.name, action.version, git_info.sha[:8])
    return actions
