"""同步引擎(ADR 0001):把 Git 事实源幂等注册进 Langfuse Prompt Registry。

- 幂等判据 = **与"最新版"比模板内容 hash**(Issue #19 AC4 / ADR 0004 坑 4):
  Langfuse 版本号由平台自增、``create_prompt`` 不可指定,旧 MLflow 版本号与
  Langfuse 自增号不互通——registry 最新版内容 hash == 事实源即跳过,不产生新版本;
  内容有变/首次 → 注册新版本;
- 新版本自动带 ``synced-from-git`` label(源标记,逐版本),逐版本溯源看
  ``commit_message``(本次 git sha + subject);tags 是 **prompt 级**账本
  (SDK 5.3.0 ``create_prompt`` 文档原话:tags applied to all versions,跨
  sync 累积、回填既有版本):分组名 + git 归属 sha/author/message +
  content_sha + source_path 串,供 UI 按分组筛选与盘全部来源指纹;
- 单向:Git → registry。sync 不晋升:晋升/回滚 = ``run_promote``(CLI ``--promote``)
  把 label 移到目标版本——Langfuse label 跨版本唯一,移标即换版(回滚就是把
  production 移回旧版本号),人工评估确认的纪律不变(ADR 0001);
- 失联/异常**抛错**:sync 是手动发布动作,失败必须显性(与运行时加载器的
  "回退不阻断"纪律相反,勿混淆)。

分层:``template_sha256``/``check_drift``/``plan_sync``/``sync_tags`` 是纯函数
(接缝 ① 单测对象,不碰平台);``run_sync``/``run_check``/``run_promote`` 经
``app.prompts.platform`` 触碰真实 registry(client 构造、``cache_ttl_seconds=0``
旁路姿势、读回形状归一都在那一条边界上),测试以 fake client 替换 ``_get_client``
接缝,平台调用姿势(含 label=latest/version)即被真实代码路径覆盖。

名字形状闸门(ADR 0004):``_select_targets`` 对每个待同步名字跑
``platform.validate_prompt_name``(禁 ``|``、HTML 样式、首尾 ``/``、保留名),
新条目形状不合在触网前即拒。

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

# Langfuse label 源标记(Issue #19 AC4):create_prompt 打上新版本即带,
# 与人工晋升的 production 区分——带此标 = 机器同步产物。
SOURCE_MARKER_LABEL = "synced-from-git"
# run_promote 缺省目标 label(= settings.LANGFUSE_PROMPTS_LABEL 的默认值)
DEFAULT_PROMOTION_LABEL = "production"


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


@dataclass
class PromoteAction:
    """一次 label 转移的结果(晋升/回滚;dry_run 时为计划)。"""

    name: str
    version: int
    label: str
    changed: bool  # 本次是否移动了 label(已在目标版本 = False)
    labels_before: List[str] = field(default_factory=list)
    labels_after: List[str] = field(default_factory=list)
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
    """git 归属 + 内容 hash 的规范映射(Langfuse 没有结构化 tag dict,
    平台侧形态见 ``sync_tags``;键集在此单测钉死)。"""
    return {
        "content_sha": template_sha256(spec.template),
        "git_sha": git_info.sha,
        "git_author": git_info.author,
        "git_message": git_info.message,
        "source_path": spec.source_path,
    }


def sync_tags(name: str, tags: Mapping[str, str]) -> List[str]:
    """平台 tags:List[str] 形态(Langfuse 不支持 dict tag)。

    tag 挂 prompt 级而非版本级(SDK 5.3.0:create_prompt 的 tags applied to
    all versions)——多次 sync 的取值累积入账,不能用来区分版本;按版本溯源
    走 ``commit_message`` 与 labels。

    首项是分组名(ADR 0004:分组分析靠 tags,prompt_group 首段即分组);其余
    ``key=value`` 串按 key 排序保证幂等可比。value 截断 120 字符防 commit subject
    异常长撑爆 tag。
    """
    from app.prompts.catalog import prompt_group

    out = [prompt_group(name)]
    out += [f"{k}={str(v)[:120]}" for k, v in sorted(tags.items())]
    return out


def git_info_for(source_path: str) -> GitInfo:
    """最后一次改动该事实源文件的 commit(sha/author/message)。

    文件未提交(新文件)时退回仓库 HEAD,并在 message 中注明——tag 里宁可标
    注"尚未提交"也不要静默 unknown。任何 git 环境异常只降为 unknown。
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


def _is_not_found(exc: Exception) -> bool:
    """Langfuse 对"prompt 名/版本/label 不存在"的结构化判定(单点在 platform,
    按 status_code=404 鸭子识别)。不识别的异常宁可上抛(失联要炸)。"""
    from app.prompts import platform

    return platform.is_prompt_not_found(exc)


def _select_targets(names: Optional[Iterable[str]]) -> Dict[str, Any]:
    """sync/check/promote 共用的名字筛选:None=全量 catalog;未知名字直接拒;
    入选名字逐个过 ADR 0004 形状闸门(触网前拦住畸形名)。"""
    from app.prompts import platform
    from app.prompts.catalog import PROMPTS

    if names is None:
        targets = dict(PROMPTS)
    else:
        wanted = list(names)
        unknown = [n for n in wanted if n not in PROMPTS]
        if unknown:
            raise KeyError(f"名字未在 catalog 登记: {unknown}")
        targets = {n: PROMPTS[n] for n in wanted}
    for name in targets:
        platform.validate_prompt_name(name)
    return targets


def _get_client() -> Any:
    """registry client 接缝(fake 注入点;构造/解耦语义见 app.prompts.platform)。"""
    from app.prompts import platform

    return platform.get_client()


def _load_latest(targets: Mapping[str, Any]) -> Dict[str, Optional[RegistryLatest]]:
    """读 registry 最新版(run_sync 与 run_check 共用同一条加载路径)。

    Langfuse 语义:``get_prompt`` 不带 version/label 时落 **production** label
    (不是最新!),因此"最新版"必须显式 ``label="latest"``(SDK 5.3.0 文档实测;
    链脚本 live 复核)。名字未注册(404)记 None;其余异常原样上抛(失联要炸)。
    读回载荷过 ``normalize_prompt_payload`` 归一,与 loader 缓存/hashes 同形状。
    """
    from app.prompts import platform

    client = _get_client()
    latest: Dict[str, Optional[RegistryLatest]] = {}
    for name in sorted(targets):
        try:
            fetched = platform.get_prompt_raw(client, name, label="latest")
        except Exception as exc:
            if not _is_not_found(exc):
                raise
            latest[name] = None
            continue
        latest[name] = RegistryLatest(
            version=int(fetched.version),
            template=platform.normalize_prompt_payload(fetched.prompt),
        )
    return latest


def run_check(
    names: Optional[Iterable[str]] = None,
) -> List[DriftFinding]:
    """对真实 registry 的只读漂移体检(CLI ``--check`` 与一致性测试共用入口)。

    与 run_sync 同一条加载路径 + 同一个 ``check_drift``,只判定不写。
    registry 不可达抛错:体检失联不能装作一致。
    """
    targets = _select_targets(names)
    return check_drift(targets, _load_latest(targets))


def run_sync(
    names: Optional[Iterable[str]] = None,
    dry_run: bool = False,
) -> List[SyncAction]:
    """对真实 registry 执行同步,返回动作清单(供 CLI 打印/审计)。

    平台版本自增不可指定:新内容 ``create_prompt`` 即产新版本,labels 带
    ``synced-from-git`` 源标记(逐版本)、``commit_message`` 带本次 git sha +
    subject(逐版本溯源),tags 带 git 归属(字符串形态,见 sync_tags:
    prompt 级账本,跨版本累积)。
    sync 是手动发布动作:registry 不可达直接抛错,让操作者知道发布没发生。
    """
    from app.prompts import platform

    targets = _select_targets(names)
    actions = plan_sync(targets, _load_latest(targets))
    if dry_run:
        return actions

    client = _get_client()
    for action in actions:
        if action.action != ACTION_REGISTER:
            continue
        spec = targets[action.name]
        git_info = git_info_for(spec.source_path)
        tags = build_tags(spec, git_info)
        commit_message = f"sync from git {git_info.sha[:8]}: {git_info.message}"[:500]
        created = client.create_prompt(
            name=action.name,
            prompt=spec.template,
            labels=[SOURCE_MARKER_LABEL],
            tags=sync_tags(action.name, tags),
            type=platform.prompt_wire_type(spec.template),
            commit_message=commit_message,
        )
        action.version = int(created.version)
        logger.info("已注册 %s v%s (git_sha=%s)", action.name, action.version, git_info.sha[:8])
    return actions


def run_promote(
    names: Optional[Iterable[str]] = None,
    label: str = DEFAULT_PROMOTION_LABEL,
    version: Optional[int] = None,
    dry_run: bool = False,
) -> List[PromoteAction]:
    """label 转移 = 晋升/回滚(Issue #19 AC4,ADR 0001 人工确认后的机器执行面)。

    Langfuse label 跨版本唯一:``update_prompt(new_labels=…)`` 把 label 挂到目标
    版本即从旧版本摘走——自动失效 SDK 本地缓存。new_labels 是**全量替换**,故
    先读目标版本现有 labels 再并集,绝不顺手删掉 synced-from-git 等标。

    - ``version`` 指定 → 移到该版本(回滚姿势);未注册/版本不存在 → 抛错显性;
    - 不指定 → 移到最新版(晋升;latest 读取姿势与 _load_latest 同源);
    - label 已在目标版本 → changed=False(no-op,不发 update);
    - sync 纪律:失联抛错,体检式静默禁止。

    平台权限注记:2025-04 起 production 属 protected label(Team/Enterprise 与
    自托管可配),API 写标需 key scope 授权——首次 live 晋升若得 403,是权限
    不是代码,复核见 Issue #19 AC5 live 门。
    """
    from app.prompts import platform

    if not label or label == "latest":
        raise ValueError("`latest` 是平台寻址伪 label,不可作为晋升目标")
    targets = _select_targets(names)
    client = _get_client()

    results: List[PromoteAction] = []
    for name in sorted(targets):
        try:
            if version is not None:
                target = platform.get_prompt_raw(client, name, version=version)
            else:
                target = platform.get_prompt_raw(client, name, label="latest")
        except Exception as exc:
            if _is_not_found(exc):
                ref = f"v{version}" if version is not None else "最新版"
                raise LookupError(f"{name}: registry 无此名字或{ref}不可达") from exc
            raise
        # 读回的 labels 要滤掉伪 label `latest`:live 首轮晋升实测(2026-12-11),
        # 按 label=latest 读回时服务端把 `latest` 一并回显,而 newLabels 拒收
        # 保留字(400 "Label 'latest' is always assigned to the latest prompt
        # version")——并集前必须剔除,否则晋升永远写不进去。
        current = sorted(l for l in (getattr(target, "labels", None) or []) if l != "latest")
        moved = label in current
        after = sorted(set(current) | {label})
        if not dry_run and not moved:
            client.update_prompt(name=name, version=int(target.version), new_labels=after)
        results.append(PromoteAction(
            name=name, version=int(target.version), label=label,
            changed=not moved, labels_before=current, labels_after=after,
            reason=("已带该 label,no-op" if moved
                    else f"dry-run: {label} → v{target.version}" if dry_run
                    else f"{label} → v{target.version}"),
        ))
    return results


def registry_roster(client: Any) -> Dict[str, Any]:
    """project 内 prompt 名册(列表 API 分页拉全,name → PromptMeta)。

    取代 ``mlflow.genai.search_prompts``(Issue #19 AC4 "列表 API"):活体盘账
    (t10 门)与链路脚本用它核对"registry 户头 == catalog 名册"及 label 在场性。
    返回的 meta 携带 name/versions/labels/tags(Langfuse REST PromptMeta)。
    """
    roster: Dict[str, Any] = {}
    page = 1
    while True:
        resp = client.api.prompts.list(page=page, limit=100, tag=None)
        rows = list(resp.data)
        for meta in rows:
            roster[meta.name] = meta
        if len(rows) < 100:  # 不满一页 = 到底(不依赖 meta.total 的聚合口径)
            return roster
        page += 1
