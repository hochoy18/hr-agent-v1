"""招聘需求资产表(ADR-0007,票 #39 票③):job_requirements。

裁定回顾(质询记录全文见 ADR-0007):
    - 需求事实源=本地表(远端 JD 只存文案,meta_data 仅副本);
    - **版本 append-only**:只插新行、不改不删旧行(回滚=重新指认旧版本号,
      CONTEXT.md「版本链」);唯一约束 (conversation_id, version) 把纪律钉进库;
    - conversation_id 锚:业务会话锚点(字符串,不强 FK——REST/链/评测路径都可能
      没有本地 conversations 行,资产表不能反被会话存在性卡住);
    - status: draft(解析即存)/ confirmed(HR 确认后追加)。
"""
import enum

from sqlalchemy import Boolean, Column, Enum, Integer, JSON, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID

from app.models.base import BaseModel


class JobRequirementStatus(str, enum.Enum):
    """版本状态(CONTEXT.md「确认版本」:draft→confirmed 都是新版本,非原地改写)。"""

    DRAFT = "draft"
    CONFIRMED = "confirmed"


class JobRequirementSource(str, enum.Enum):
    """写入通道留痕:同一会话可能从链/REST 两侧追加版本,读侧要能追是谁写的。"""

    AGENT_CHAIN = "agent_chain"
    REST = "rest"


class JobRequirement(BaseModel):
    """招聘需求版本行(一行=一个版本号;fields=该版本的归一化 wire 14 键副本)。"""

    __tablename__ = "job_requirements"
    __table_args__ = (
        # append-only 的版本单调性由库面约束兜底:同 (会话,版本号) 二次写=IntegrityError,
        # service 层永远以 max+1 插入,正常路径不触发——触发即并发/逻辑 bug,宁炸不脏。
        UniqueConstraint("conversation_id", "version", name="uq_job_requirements_conversation_version"),
    )

    conversation_id = Column(String(255), nullable=False, index=True, comment="业务会话锚点(字符串,不强 FK)")
    version = Column(Integer, nullable=False, comment="版本号,会话内自 1 起单调递增(append-only)")
    status = Column(
        Enum(JobRequirementStatus, values_callable=lambda e: [i.value for i in e]),
        default=JobRequirementStatus.DRAFT,
        nullable=False,
        comment="draft/confirmed(CONTEXT.md「确认版本」)",
    )
    fields = Column(JSON, nullable=False, comment="归一化 wire 键集副本(NORMALIZED_FIELDS)")
    missing_fields = Column(JSON, nullable=True, comment="必填缺失清单(与 fields 同版本同判据写入)")
    channel = Column(String(16), nullable=True, comment="解析通道 strict/legacy")
    degraded = Column(Boolean, default=False, nullable=False, comment="该版本解析是否降级")
    source = Column(
        Enum(JobRequirementSource, values_callable=lambda e: [i.value for i in e]),
        nullable=False,
        comment="写入通道:agent_chain/rest",
    )
    user_id = Column(UUID(as_uuid=True), nullable=True, comment="归属用户(链 configurable / REST 当前用户)")

    def __repr__(self):
        return (
            f"<JobRequirement(conversation_id='{self.conversation_id}', "
            f"version={self.version}, status='{self.status}')>"
        )
