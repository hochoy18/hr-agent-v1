"""job_requirements 版本链单测(#39 票③验收:表+repository+版本链、append-only 约束、deprecated 回退)。

DB 面:aiosqlite 内存库 + StaticPool(:memory: 跨连接共享);PG UUID 列在 sqlite
上按 sqlalchemy 2.x 通用 Uuid 规则编译/绑定(spine 已活体验证 create_all 可行),
user_id 往返也入钉——真库切换风险显性化。
"""
from __future__ import annotations

import uuid
from typing import AsyncIterator, Dict

import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models.job_requirement import JobRequirement, JobRequirementSource, JobRequirementStatus
from app.services.job_requirement_service import (
    JobRequirementService,
    record_from_remote_meta,
)

CONV = "conv-39-a"


def make_fields(**overrides) -> Dict:
    base = {
        "job_title": "JAVA开发工程师",
        "location": "北京",
        "salary": "15-20K",
        "experience": "3-5年",
        "education": "本科",
        "skills": ["Java", "Spring"],
        "skills_detail": [{"name": "Java", "required": True}, {"name": "Spring", "required": False}],
        "min_degree": "本科",
        "min_years": 3,
        "weights": {"skills": 40, "experience": 25, "education": 20, "additional": 15},
    }
    base.update(overrides)
    return base


@pytest_asyncio.fixture
async def session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(JobRequirement.__table__.create)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as db:
        yield db
    await engine.dispose()


class TestAppendOnlyVersionChain:
    @pytest.mark.asyncio
    async def test_draft_versions_monotonic(self, session: AsyncSession) -> None:
        svc = JobRequirementService(session)
        v1 = await svc.append_version(
            CONV, make_fields(), status=JobRequirementStatus.DRAFT, source=JobRequirementSource.REST,
            channel="strict",
        )
        v2 = await svc.append_version(
            CONV, make_fields(job_title="高级JAVA工程师"), status=JobRequirementStatus.DRAFT,
            source=JobRequirementSource.REST, channel="strict",
        )
        assert (v1.version, v2.version) == (1, 2)
        # append-only:追加新版本后,旧版本行原文还在、字段未被动过
        listed = await svc.list_versions(CONV)
        assert [r.version for r in listed] == [1, 2]
        assert listed[0].fields["job_title"] == "JAVA开发工程师"

    @pytest.mark.asyncio
    async def test_confirmed_appends_never_rewrites(self, session: AsyncSession) -> None:
        svc = JobRequirementService(session)
        await svc.append_version(CONV, make_fields(), status=JobRequirementStatus.DRAFT, source=JobRequirementSource.AGENT_CHAIN)
        await svc.append_version(
            CONV, make_fields(salary="20-30K"), status=JobRequirementStatus.CONFIRMED,
            source=JobRequirementSource.AGENT_CHAIN, missing_fields=[],
        )
        listed = await svc.list_versions(CONV)
        assert [(r.version, r.status) for r in listed] == [
            (1, JobRequirementStatus.DRAFT),
            (2, JobRequirementStatus.CONFIRMED),
        ]  # draft→confirmed 是新版本行,不是把 v1 原地改写

    @pytest.mark.asyncio
    async def test_same_status_same_fields_replay_deduped(self, session: AsyncSession) -> None:
        """重放去重:LangGraph resume 重跑/客户端重试不得制造版本噪声。"""
        svc = JobRequirementService(session)
        first = await svc.append_version(CONV, make_fields(), status=JobRequirementStatus.CONFIRMED, source=JobRequirementSource.REST)
        again = await svc.append_version(CONV, make_fields(), status=JobRequirementStatus.CONFIRMED, source=JobRequirementSource.REST)
        assert again.id == first.id
        assert await svc.list_versions(CONV) == [first]

    @pytest.mark.asyncio
    async def test_same_status_different_fields_creates_version(self, session: AsyncSession) -> None:
        svc = JobRequirementService(session)
        await svc.append_version(CONV, make_fields(), status=JobRequirementStatus.CONFIRMED, source=JobRequirementSource.REST)
        second = await svc.append_version(
            CONV, make_fields(weights={**make_fields()["weights"], "skills": 50}),
            status=JobRequirementStatus.CONFIRMED, source=JobRequirementSource.REST,
        )
        assert second.version == 2

    @pytest.mark.asyncio
    async def test_unique_constraint_blocks_same_version(self, session: AsyncSession) -> None:
        """库面 append-only 兜底:绕过 service 直插重复 (conversation_id, version) 必炸。"""
        session.add(JobRequirement(
            conversation_id=CONV, version=1, status=JobRequirementStatus.DRAFT,
            fields=make_fields(), missing_fields=[], channel="strict", degraded=False,
            source=JobRequirementSource.REST,
        ))
        await session.commit()
        session.add(JobRequirement(
            conversation_id=CONV, version=1, status=JobRequirementStatus.CONFIRMED,
            fields=make_fields(), missing_fields=[], channel="strict", degraded=False,
            source=JobRequirementSource.REST,
        ))
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

    @pytest.mark.asyncio
    async def test_conversation_isolation(self, session: AsyncSession) -> None:
        svc = JobRequirementService(session)
        await svc.append_version(CONV, make_fields(), status=JobRequirementStatus.DRAFT, source=JobRequirementSource.REST)
        other = await svc.append_version("conv-39-b", make_fields(), status=JobRequirementStatus.DRAFT, source=JobRequirementSource.REST)
        assert other.version == 1  # 版本号按会话独立计数

    @pytest.mark.asyncio
    async def test_user_id_roundtrip(self, session: AsyncSession) -> None:
        svc = JobRequirementService(session)
        uid = uuid.uuid4()
        row = await svc.append_version(
            CONV, make_fields(), status=JobRequirementStatus.DRAFT,
            source=JobRequirementSource.AGENT_CHAIN, user_id=uid,
        )
        fetched = await svc.get_version(CONV, row.version)
        assert fetched is not None
        assert str(fetched.user_id) == str(uid)  # sqlite 文本列往返不损

    @pytest.mark.asyncio
    async def test_rollback_means_repointing_old_version(self, session: AsyncSession) -> None:
        """CONTEXT.md「版本链」:回滚=重新指认旧版本号,历史行永不变。"""
        svc = JobRequirementService(session)
        v1 = await svc.append_version(CONV, make_fields(), status=JobRequirementStatus.CONFIRMED, source=JobRequirementSource.REST)
        v2 = await svc.append_version(CONV, make_fields(salary="5-6K"), status=JobRequirementStatus.CONFIRMED, source=JobRequirementSource.REST)
        pointed = await svc.get_version(CONV, v1.version)
        assert pointed is not None and pointed.fields["salary"] == "15-20K"
        assert v2.version == 2  # v2 仍在链上,不被删除

    @pytest.mark.asyncio
    async def test_no_update_delete_api(self, session: AsyncSession) -> None:
        """repository 防回流:票载「只增不删」——服务面不得出现改写/删除口。"""
        svc = JobRequirementService(session)
        for banned in ("update_version", "delete_version", "set_current", "rollback_to"):
            assert not hasattr(svc, banned), banned


class TestDownstreamResolve:
    @pytest.mark.asyncio
    async def test_only_confirmed_counts(self, session: AsyncSession) -> None:
        svc = JobRequirementService(session)
        await svc.append_version(CONV, make_fields(), status=JobRequirementStatus.DRAFT, source=JobRequirementSource.REST)
        assert await svc.resolve_for_downstream(CONV) is None  # draft 不是事实源
        confirmed = await svc.append_version(
            CONV, make_fields(), status=JobRequirementStatus.CONFIRMED,
            source=JobRequirementSource.REST, channel="strict",
        )
        record = await svc.resolve_for_downstream(CONV)
        assert record is not None
        assert record.version == confirmed.version == 2
        assert record.status == "confirmed" and record.deprecated is False
        assert record.fields["min_years"] == 3 and record.fields["skills_detail"][0]["required"] is True

    def test_remote_meta_fallback_is_deprecated(self) -> None:
        meta = {"job_requirement": make_fields(), "missing_fields": ["salary"]}
        record = record_from_remote_meta(CONV, meta)
        assert record is not None
        assert record.deprecated is True and record.version is None
        assert record.status == "legacy_copy" and record.source == "remote_jd_meta"

    @pytest.mark.parametrize("meta", [{}, {"job_requirement": "not-a-dict"}, None])
    def test_remote_meta_missing_shapes_none(self, meta) -> None:
        assert record_from_remote_meta(CONV, meta or {}) is None
