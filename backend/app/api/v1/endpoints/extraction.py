"""提取能力清单端点(Issue #53 M-1a / 设计 v2.2 §6)。

GET /extraction/capabilities:一条只读路由,直接透出包内 ``capabilities()``
纯函数的实时支持集——**无状态、无缓存**(缓存会造出第二事实源,正违 G4)。
N2 裁决 a:**前端不接**——四处 accept/文案漂移(T4-1)保留现状,fetch+回退
常量的接线归收口票 R-3;v1 消费方 = 测试断言、运维排查、后续票。

鉴权沿用仓内 GET 端点惯例(get_current_user);本响应只含能力元数据,无 PII。
"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends

from app.api.deps import get_current_user
from app.extraction import EXTRACTION_VERSION, SCHEMA_VERSION, capabilities
from app.schemas.user import User as UserSchema

router = APIRouter()


@router.get("/capabilities")
async def get_extraction_capabilities(
    current_user: UserSchema = Depends(get_current_user),
) -> Dict[str, Any]:
    """类型×引擎×限额实时支持集(单一事实源,§6;键值形状见包 docstring)。"""
    return {
        "schema_version": SCHEMA_VERSION,
        "extraction_version": EXTRACTION_VERSION,
        "types": capabilities(),
    }
