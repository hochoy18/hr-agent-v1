"""招聘需求资产服务(ADR-0007,#39 票③):job_requirements 版本链的唯一读写口。

纪律(CONTEXT.md「版本链」「确认版本」):
    - **append-only**:只插新行——本模块没有任何 update/delete 方法;版本号
      = 会话内 max+1,库面唯一约束 (conversation_id, version) 兜底;
    - **回滚=重新指认旧版本号**,不是改写历史(get_version 供下游按版本消费);
    - **下游只认 confirmed**:resolve_for_downstream 返回最新确认版本;
    - 存量回退:本地无行时由链侧读 remote JD meta_data 副本,record_from_remote_meta
      打 **deprecated=True**(只读、不再演进);
    - 同内容重放去重:最新版的 status+fields 完全相同 → 返回既有行不追加
      (LangGraph resume 重跑/客户端重试不制造版本噪声;append-only 不受损)。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Optional, Type, TypeVar, Union

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.job_requirement import (
    JobRequirement,
    JobRequirementSource,
    JobRequirementStatus,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RequirementRecord:
    """下游消费视图:字段副本 + 版本号 + 是否存量回退(deprecated)。"""

    conversation_id: str
    version: Optional[int]  # 远端 meta 回退无版本号——None 即「未资产化」信号
    status: str
    fields: Dict[str, Any]
    missing_fields: List[str]
    channel: Optional[str]
    degraded: bool
    source: str
    deprecated: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "version": self.version,
            "status": self.status,
            "fields": self.fields,
            "missing_fields": self.missing_fields,
            "channel": self.channel,
            "degraded": self.degraded,
            "source": self.source,
            "deprecated": self.deprecated,
        }


def record_from_row(row: JobRequirement) -> RequirementRecord:
    status_value = row.status.value if isinstance(row.status, JobRequirementStatus) else str(row.status)
    source_value = row.source.value if isinstance(row.source, JobRequirementSource) else str(row.source)
    return RequirementRecord(
        conversation_id=row.conversation_id,
        version=row.version,
        status=status_value,
        fields=row.fields or {},
        missing_fields=list(row.missing_fields or []),
        channel=row.channel,
        degraded=bool(row.degraded),
        source=source_value,
        deprecated=False,
    )


def record_from_remote_meta(
    conversation_id: str,
    meta: Dict[str, Any],
    *,
    channel: Optional[str] = "legacy",
    degraded: bool = True,
) -> Optional[RequirementRecord]:
    """存量只读回退:remote JD meta_data.job_requirement 副本 → deprecated 记录。

    副本缺失/形状不对一律 None(不造假数据);无版本号=尚未资产化,下游按
    「首份 confirmed 落库即接管」处理(票③ #40 接线时的语义)。
    """
    fields = meta.get("job_requirement") if isinstance(meta, dict) else None
    if not isinstance(fields, dict):
        return None
    return RequirementRecord(
        conversation_id=conversation_id,
        version=None,
        status="legacy_copy",
        fields=fields,
        missing_fields=list(meta.get("missing_fields") or []),
        channel=channel,
        degraded=degraded,
        source="remote_jd_meta",
        deprecated=True,
    )


class JobRequirementService:
    """版本链 repository:注入 AsyncSession;链侧持久失败只 WARNING 不中断(调用方兜)。"""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def append_version(
        self,
        conversation_id: str,
        fields: Dict[str, Any],
        *,
        status: JobRequirementStatus,
        source: JobRequirementSource,
        missing_fields: Optional[List[str]] = None,
        channel: Optional[str] = None,
        degraded: bool = False,
        user_id: Any = None,
    ) -> JobRequirement:
        """追加一个版本(max+1 只插)。同 status+同 fields 的最新版重放→幂等返回既有行。"""
        latest = await self.get_latest(conversation_id)
        if latest is not None:
            # 枚举/裸串两态统一按 value 比(str 比较已覆盖 ==/is,review-1 化简)
            same_status = str(getattr(latest.status, "value", latest.status)) == str(
                getattr(status, "value", status)
            )
            if same_status and (latest.fields or {}) == fields:
                return latest

        current_max = await self.db.execute(
            select(func.max(JobRequirement.version)).where(
                JobRequirement.conversation_id == conversation_id
            )
        )
        next_version = int(current_max.scalar() or 0) + 1
        row = JobRequirement(
            conversation_id=conversation_id,
            version=next_version,
            status=status,
            fields=fields,
            missing_fields=list(missing_fields or []),
            channel=channel,
            degraded=bool(degraded),
            source=source,
            user_id=user_id,
        )
        self.db.add(row)
        await self.db.commit()
        await self.db.refresh(row)
        return row

    async def get_latest(
        self,
        conversation_id: str,
        status: Optional[JobRequirementStatus] = None,
    ) -> Optional[JobRequirement]:
        stmt = select(JobRequirement).where(JobRequirement.conversation_id == conversation_id)
        if status is not None:
            stmt = stmt.where(JobRequirement.status == status)
        stmt = stmt.order_by(JobRequirement.version.desc()).limit(1)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_confirmed_latest(self, conversation_id: str) -> Optional[JobRequirement]:
        return await self.get_latest(conversation_id, status=JobRequirementStatus.CONFIRMED)

    async def get_version(self, conversation_id: str, version: int) -> Optional[JobRequirement]:
        stmt = select(JobRequirement).where(
            JobRequirement.conversation_id == conversation_id,
            JobRequirement.version == version,
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def list_versions(self, conversation_id: str) -> List[JobRequirement]:
        stmt = (
            select(JobRequirement)
            .where(JobRequirement.conversation_id == conversation_id)
            .order_by(JobRequirement.version.asc())
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def resolve_for_downstream(self, conversation_id: str) -> Optional[RequirementRecord]:
        """下游唯一读口:**只认最新 confirmed**;无 confirmed → None(链侧再走远端 meta 回退)。"""
        row = await self.get_confirmed_latest(conversation_id)
        return record_from_row(row) if row is not None else None


E = TypeVar("E", bound=Enum)


def _to_enum(enum_cls: Type[E], value: Union[str, E, Any]) -> Optional[E]:
    """枚举/裸串两态归一;不可识别 → None(调用方记 WARNING 跳过)。

    枚举分支供 get_latest 等既有调用形态透传,裸串分支服务两侧记账口。
    """
    if isinstance(value, enum_cls):
        return value
    try:
        return enum_cls(value)
    except ValueError:
        return None


async def append_version_safe(
    db: Any,
    conversation_id: Optional[str],
    fields: Dict[str, Any],
    *,
    status: Union[str, JobRequirementStatus],
    source: Union[str, JobRequirementSource],
    missing_fields: Optional[List[str]] = None,
    channel: Optional[str] = None,
    degraded: bool = False,
    user_id: Any = None,
) -> Optional[int]:
    """记账层唯一安全写口(ADR-0007 Consequences,#39 review-1 收敛)。

    链侧 `_persist_job_requirement` 与 REST 侧 `_persist_parse_draft` 共用此函数:
    无 db/无 conversation_id 静默跳过;status/source 接受枚举或裸串,不可识别记
    WARNING 跳过;**写失败只 WARNING 永不抛**——需求资产是记账层,不得中断
    生成链或解析响应。返回版本号供留痕,失败/跳过为 None。
    """
    if db is None or not conversation_id:
        return None
    status_enum = _to_enum(JobRequirementStatus, status)
    source_enum = _to_enum(JobRequirementSource, source)
    if status_enum is None or source_enum is None:
        logger.warning(
            "append_version_safe 非法 status/source: %s/%s,跳过写入", status, source
        )
        return None
    try:
        row = await JobRequirementService(db).append_version(
            conversation_id,
            fields,
            status=status_enum,
            source=source_enum,
            missing_fields=missing_fields,
            channel=channel,
            degraded=degraded,
            user_id=user_id,
        )
        return row.version
    except Exception as exc:
        logger.warning(
            "job_requirements 版本写入失败(记账层不中断调用方): conv=%s status=%s (%s: %s)",
            conversation_id, status, type(exc).__name__, exc,
        )
        return None
