"""同步引擎(ADR 0001):把 Git 事实源幂等注册进 MLflow Prompt Registry。

- 幂等判据 = 模板内容 hash(``content_sha``):与 registry 最新版一致则跳过,不产生新版本;
- 新版本自动带 git 归属 tag(sha/author/message)+ content_sha + source_path,
  供 UI 回溯每次文案改动的来源;
- 单向:Git → registry。不做晋升——@production 由人工在评估确认后移动(ADR 0001);
- 失联/异常**抛错**:sync 是手动发布动作,失败必须显性(与运行时加载器的
  "回退不阻断"纪律相反,勿混淆)。

分层:``template_sha256``/``check_drift``/``plan_sync`` 是纯函数(接缝 ① 单测对象,
不碰 mlflow);``run_sync``/``run_check`` 才绑真实 registry 与 git,分别由
scripts/sync_prompts.py 的默认模式与 ``--check`` 调用。

漂移校验只有一套实现(T6,AC3):``check_drift`` 用 ``template_sha256`` 对比
事实源 ↔ registry 最新版,``plan_sync`` 是它在 sync 侧的视图(register/skip),
``run_check``(CLI ``--check``)与 pytest 一致性测试
(tests/test_prompt_consistency.py)消费同一 ``check_drift``——不存在第二套 hash
或第二套比较逻辑。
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

# 漂移状态(T6:一致性测试与 sync --check 共用的判定枚举)
STATUS_IN_SYNC = "in_sync"  # registry 最新版内容 == 事实源
STATUS_DRIFTED = "drifted"  # 两边内容不等(事实源改了没 sync,或 UI 手改 registry)
STATUS_MISSING = "missing"  # registry 尚无此名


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
class DriftFinding:
    """单个 prompt 的漂移判定结果(纯数据,一致性测试/CLI/sync 计划共用)。"""

    name: str
    status: str  # STATUS_IN_SYNC / STATUS_DRIFTED / STATUS_MISSING
    registry_version: Optional[int] = None  # registry 最新版号(missing 时无)
    catalog_sha: str = ""  # 事实源内容的 canonical hash
    registry_sha: Optional[str] = None  # registry 最新版同判据 hash


def check_drift(
    catalog: Mapping[str, Any],
    latest: Mapping[str, Optional[RegistryLatest]],
) -> List[DriftFinding]:
    """漂移校验的唯一实现:逐名字对比 ``template_sha256(事实源)`` 与
    ``template_sha256(registry 最新版)``。

    方向无关——registry 落后(Git 改了没 sync)与 registry 超前(UI 手改)都是
    DRIFTED;以 Git 为准重跑 sync 即回到 IN_SYNC(ADR 0001)。
    """
    findings: List[DriftFinding] = []
    for name in sorted(catalog):
        catalog_sha = template_sha256(catalog[name].template)
        cur = latest.get(name)
        if cur is None:
            findings.append(DriftFinding(name, STATUS_MISSING, catalog_sha=catalog_sha))
        else:
            registry_sha = template_sha256(cur.template)
            status = STATUS_IN_SYNC if registry_sha == catalog_sha else STATUS_DRIFTED
            findings.append(
                DriftFinding(name, status, registry_version=cur.version,
                             catalog_sha=catalog_sha, registry_sha=registry_sha)
            )
    return findings


def drift_reason(finding: DriftFinding) -> str:
    """给一致性测试失败信息与 CLI 输出用的一句话可读判据(自含名字)。"""
    if finding.status == STATUS_MISSING:
        return f"{finding.name}: registry 未注册(事实源 sha {finding.catalog_sha[:12]})"
    if finding.status == STATUS_DRIFTED:
        return (
            f"{finding.name}: 内容与事实源不符(registry v{finding.registry_version} "
            f"sha {str(finding.registry_sha)[:12]} ≠ 事实源 sha {finding.catalog_sha[:12]},跑 sync)"
        )
    return f"{finding.name}: 内容一致(v{finding.registry_version})"


def plan_sync(
    catalog: Mapping[str, Any],
    latest: Mapping[str, Optional[RegistryLatest]],
) -> List[SyncAction]:
    """纯决策:每个 catalog 条目对比 registry 最新版,内容一致则 skip。

    本函数是 ``check_drift`` 的 sync 侧视图(T6 起)——幂等判据与一致性测试
    同一把尺子,只有展示文案的映射不同。``latest[name]`` 为 None 表示 registry
    无此名;比较用模板 canonical hash,与 tag 里的 content_sha 同判据(双保险:
    即使 tag 缺失/被人改乱,内容不等仍会注册)。
    """
    actions: List[SyncAction] = []
    for f in check_drift(catalog, latest):
        if f.status == STATUS_MISSING:
            actions.append(SyncAction(f.name, ACTION_REGISTER, reason=f"新注册(content_sha={f.catalog_sha[:12]})"))
        elif f.status == STATUS_DRIFTED:
            actions.append(SyncAction(f.name, ACTION_REGISTER, reason=f"内容有漂移(v{f.registry_version} → 新版本,sha {f.catalog_sha[:12]})"))
        else:
            actions.append(SyncAction(f.name, ACTION_SKIP, version=f.registry_version, reason=f"内容未变,幂等跳过(v{f.registry_version})"))
    return actions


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


def _select_targets(names: Optional[Iterable[str]]) -> Dict[str, Any]:
    """sync/check 共用的名字筛选:None=全量 catalog;未知名字直接拒。"""
    from app.prompts.catalog import PROMPTS

    if names is None:
        return dict(PROMPTS)
    wanted = list(names)
    unknown = [n for n in wanted if n not in PROMPTS]
    if unknown:
        raise KeyError(f"名字未在 catalog 登记: {unknown}")
    return {n: PROMPTS[n] for n in wanted}


def _load_latest(targets: Mapping[str, Any]) -> Dict[str, Optional[RegistryLatest]]:
    """读 registry 最新版(run_sync 与 run_check 共用同一条加载路径)。

    名字未注册记 None;"未注册"之外的异常原样上抛(失联要炸)。
    """
    import mlflow.genai

    latest: Dict[str, Optional[RegistryLatest]] = {}
    for name in sorted(targets):
        try:
            pv = mlflow.genai.load_prompt(name)  # 不带版本 → 最新版
            latest[name] = None if pv is None else RegistryLatest(version=int(pv.version), template=pv.template)
        except Exception as exc:
            if not _is_not_found(exc):
                raise
            latest[name] = None
    return latest


def run_check(
    names: Optional[Iterable[str]] = None,
    tracking_uri: Optional[str] = None,
) -> List[DriftFinding]:
    """对真实 registry 的只读漂移体检(CLI ``--check`` 与一致性测试共用入口)。

    与 run_sync 同一条加载路径 + 同一个 ``check_drift``,只判定不写。
    registry 不可达抛错:体检失联不能装作一致。
    """
    import mlflow
    from app.core.config import settings

    targets = _select_targets(names)
    mlflow.set_tracking_uri(tracking_uri or settings.MLFLOW_TRACKING_URI)
    return check_drift(targets, _load_latest(targets))


def run_sync(
    names: Optional[Iterable[str]] = None,
    dry_run: bool = False,
    tracking_uri: Optional[str] = None,
) -> List[SyncAction]:
    """对真实 registry 执行同步,返回动作清单(供 CLI 打印/审计)。

    sync 是手动发布动作:registry 不可达直接抛错,让操作者知道发布没发生。
    """
    import mlflow
    from app.core.config import settings

    targets = _select_targets(names)

    mlflow.set_tracking_uri(tracking_uri or settings.MLFLOW_TRACKING_URI)
    # register_prompt 会把名字追加进 tag `_mlflow_experiment_ids`(UI 的实验×prompt 关联视图);
    # 不显式 set_experiment 会落进 Default(0),污染默认实验。关联到业务主实验。
    mlflow.set_experiment(settings.MLFLOW_EXPERIMENT_NAME)

    actions = plan_sync(targets, _load_latest(targets))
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
