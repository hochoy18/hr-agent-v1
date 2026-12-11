#!/usr/bin/env python3
"""Langfuse 读回工具:冒烟脚本(p0/p1;PR-3 转写 p2–p10 时复用)的公共断言层。

平台事实(SDK 5.3.0 + cloud v4 实测,2026-12-10):
  - v1 `GET /api/public/traces/{id}` 与 `GET /api/public/traces` 已退役(HTTP 410);
    trace 级字段改从 v2 metrics(observations 视图)与 observation 行读取;
  - `api.observations.get_many(trace_id|session_id|user_id, fields="core,basic,io,metadata,usage")`
    行上直接携带 session_id/user_id/environment/usage_details/parent_observation_id;
  - tags/traceName 用 `GET /api/public/v2/metrics?query={...}`(view=observations,
    高基数维度需 orderBy count_count + config.row_limit)。
"""
from __future__ import annotations

import base64
import datetime
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))


_METRICS_CACHE: Dict[str, Any] = {}


def ensure_client():
    """初始化门面并返回 Langfuse client;失败返回 None(调用方决定是否终止)。"""
    from app.core.observability import get_client, init_observability

    if not init_observability():
        return None
    return get_client()


def _rows_to_dicts(rows: List[Any]) -> List[Dict[str, Any]]:
    out = []
    for r in rows:
        d = r.model_dump() if hasattr(r, "model_dump") else dict(vars(r))
        out.append(d)
    return out


def wait_for_rows(
    client,
    *,
    trace_id: Optional[str] = None,
    session_id: Optional[str] = None,
    user_id: Optional[str] = None,
    timeout: int = 90,
    min_rows: int = 1,
    settle: float = 3.0,
    predicate=None,
) -> List[Dict[str, Any]]:
    """轮询读回 observation 行,达到 min_rows 后多等 settle 秒收子 span。

    predicate(rows) 给出时以它为准(根 span 最后落库,min_rows 可能提前放行)。
    """
    deadline = time.time() + timeout
    rows: List[Dict[str, Any]] = []
    while time.time() < deadline:
        try:
            res = client.api.observations.get_many(
                trace_id=trace_id,
                session_id=session_id,
                user_id=user_id,
                fields="core,basic,io,metadata,usage",
                limit=100,
            )
            rows = _rows_to_dicts(res.data or [])
        except Exception as exc:
            print(f"    get_many 异常(重试): {type(exc).__name__}: {str(exc)[:120]}")
            rows = []
        if (predicate(rows) if predicate else len(rows) >= min_rows):
            time.sleep(settle)
            try:
                res = client.api.observations.get_many(
                    trace_id=trace_id,
                    session_id=session_id,
                    user_id=user_id,
                    fields="core,basic,io,metadata,usage",
                    limit=100,
                )
                rows = _rows_to_dicts(res.data or []) or rows
            except Exception:
                pass
            return rows
        time.sleep(3)
    return rows


def metrics(
    *,
    dimensions: List[str],
    filters: Optional[List[Dict[str, str]]] = None,
    view: str = "observations",
    window_min: int = 60,
    row_limit: int = 100,
) -> List[Dict[str, Any]]:
    """v2 metrics 查询;dimensions 含 traceId 等高基数列时自动补 orderBy/row_limit。

    平台配额:100 次/周期(cloud 实测,超限 retry-after 可达小时级),故
    ①进程内 60s TTL 缓存(同参轮询只花一次配额);②短退避:仅当
    retry-after ≤ 20s 才重试,长窗口直接抛错让调用方显式处理。
    """
    import httpx

    from app.core.config import settings

    key = json.dumps([view, sorted(dimensions), filters or [], row_limit],
                     sort_keys=True, ensure_ascii=False)
    hit = _METRICS_CACHE.get(key)
    if hit and time.time() - hit[0] < 60:
        return hit[1]

    auth = base64.b64encode(
        f"{settings.LANGFUSE_PUBLIC_KEY}:{settings.LANGFUSE_SECRET_KEY}".encode()
    ).decode()
    now = datetime.datetime.now(datetime.timezone.utc)
    q: Dict[str, Any] = {
        "view": view,
        "dimensions": [{"field": d} for d in dimensions],
        "metrics": [{"measure": "count", "aggregation": "count", "type": "integer"}],
        "filters": filters or [],
        "orderBy": [{"field": "count_count", "direction": "desc"}],
        "config": {"row_limit": row_limit},
        "fromTimestamp": (now - datetime.timedelta(minutes=window_min)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "toTimestamp": (now + datetime.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    for attempt in range(3):
        r = httpx.get(
            settings.LANGFUSE_BASE_URL.rstrip("/") + "/api/public/v2/metrics",
            headers={"Authorization": f"Basic {auth}"},
            params={"query": json.dumps(q)},
            timeout=30,
        )
        if r.status_code == 429:
            ra = int(r.headers.get("retry-after") or "0")
            if ra > 20 or attempt == 2:
                raise RuntimeError(
                    f"metrics 配额受限(429, retry-after={ra}s);"
                    "cloud 实测 100 次/周期,勿密集复跑冒烟脚本"
                )
            time.sleep(min(ra + 1, 20))
            continue
        r.raise_for_status()
        data = r.json().get("data", [])
        _METRICS_CACHE[key] = (time.time(), data)
        return data
    return []


def tags_for(client, session_id: str, *, window_min: int = 60) -> List[str]:
    """该 session 下全部 observation 的 tags 并集(trace 级标签聚合读法)。"""
    rows = metrics(
        dimensions=["tags"],
        filters=[{"column": "sessionId", "operator": "=", "value": session_id, "type": "string"}],
        window_min=window_min,
    )
    return sorted({t for r in rows for t in (r.get("tags") or [])})


def trace_names(client, session_id: str, *, window_min: int = 60) -> List[Optional[str]]:
    rows = metrics(
        dimensions=["traceName"],
        filters=[{"column": "sessionId", "operator": "=", "value": session_id, "type": "string"}],
        window_min=window_min,
    )
    return [r.get("traceName") for r in rows]


def obj(value: Any) -> Dict[str, Any]:
    """observation 行上的 input/output 归一化:REST 可能原样回 JSON 字符串或裸文本。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            return {"_raw": value}
        return parsed if isinstance(parsed, dict) else {"_value": parsed}
    if value is None:
        return {}
    return {"_value": value}


def by_name(rows: List[Dict[str, Any]], substr: str) -> Optional[Dict[str, Any]]:
    return next((r for r in rows if substr in (r.get("name") or "")), None)


def all_types(rows: List[Dict[str, Any]]) -> List[str]:
    return sorted({str(r.get("type")) for r in rows})


def has_parent_chain(rows: List[Dict[str, Any]], parent_substr: str, child_substr: str) -> bool:
    parent = by_name(rows, parent_substr)
    child = by_name(rows, child_substr)
    return bool(parent and child and child.get("parent_observation_id") == parent.get("id"))


def flatten_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
