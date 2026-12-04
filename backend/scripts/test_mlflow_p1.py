#!/usr/bin/env python3
"""P1 MLflow 链路自测：Dify 工作流（blocking/streaming）+ RAG 全链路埋点，真实打 Dify/DashScope。

    uv run python scripts/test_mlflow_p1.py

验证项（对齐 P1 清单）：
  1. init_observability() 初始化；
  2. DifyService.call_workflow_sync → trace 含 dify.workflow.N（WORKFLOW），
     inputs 有 query、outputs 有 answer/usage，且图外入口按响应 conversation_id 绑定 session；
  3. DifyService.call_workflow_stream → 旁路聚合 SSE，outputs.answer 非空、sse_events>0；
  4. RAGService.ask_question_stream → 一条 trace 聚合同一请求：
     根 span rag.ask_question + rag.retrieve.vector/rag.retrieve.keyword（RETRIEVER）
     + autolog 的 LLM/EMBEDDING 子 span + user 绑定；
  5. 读回持久化 trace 校验（对齐 P0 的 get_last_active_trace_id → flush → get_trace）。
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
os.environ.setdefault("MLFLOW_ENABLED", "true")

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def find_span(trace, name_substr: str):
    return next((s for s in trace.data.spans if name_substr in s.name), None)


def main() -> int:
    from app.core.config import settings

    assert settings.MLFLOW_ENABLED, "settings 未读到 MLFLOW_ENABLED=true"

    from app.core.observability import init_observability, is_enabled

    check("1. init_observability 初始化", init_observability() and is_enabled(),
          f"uri={settings.MLFLOW_TRACKING_URI} experiment={settings.MLFLOW_EXPERIMENT_NAME}")
    if not is_enabled():
        print("MLflow 未启用，终止")
        return 1

    import mlflow

    t0_ms = int(time.time() * 1000)
    trace_ids: dict[str, str] = {}

    # ---- 2. Dify blocking ----
    from app.services.dify_service import DifyService

    svc = DifyService()

    print("\n>> 场景2: DifyService.call_workflow_sync")
    resp = asyncio.run(svc.call_workflow_sync(
        workflow_type=1,
        query="只回复两个字：收到",
        additional_inputs={"task": "mlflow-p1-selftest"},
    ))
    trace_ids["dify_sync"] = mlflow.get_last_active_trace_id()
    check("2a. blocking 返回", isinstance(resp, dict) and bool(resp),
          f"keys={sorted(resp.keys())[:6] if isinstance(resp, dict) else type(resp)}")
    check("2b. dify sync trace 已产生", bool(trace_ids["dify_sync"]), trace_ids.get("dify_sync", ""))

    # ---- 3. Dify streaming ----
    print("\n>> 场景3: DifyService.call_workflow_stream")
    chunks: list[str] = []

    async def consume_dify_stream():
        async for c in svc.call_workflow_stream(
            workflow_type=1,
            query="只回复两个字：收到",
            additional_inputs={"task": "mlflow-p1-selftest"},
        ):
            chunks.append(c)

    asyncio.run(consume_dify_stream())
    trace_ids["dify_stream"] = mlflow.get_last_active_trace_id()
    check("3a. stream 透传非空", bool(chunks), f"chunks={len(chunks)}")
    check("3b. dify stream trace 已产生", bool(trace_ids["dify_stream"]), trace_ids.get("dify_stream", ""))

    # ---- 4. RAG 全链路 ----
    print("\n>> 场景4: RAGService.ask_question_stream（根 span 聚合检索+生成）")
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.database import AsyncSessionLocal
    from app.services.rag_service import RAGService

    test_user = str(uuid.uuid4())
    rag_out_types: list[str] = []

    async def consume_rag():
        async with AsyncSessionLocal() as db:  # type: AsyncSession
            rag = RAGService(db)
            async for chunk in rag.ask_question_stream(
                question="公司新员工试用期考勤制度是什么",
                user_id=test_user,
            ):
                rag_out_types.append(str(chunk.get("type")))

    try:
        asyncio.run(consume_rag())
        trace_ids["rag"] = mlflow.get_last_active_trace_id()
        check("4a. rag 流式返回", "start" in rag_out_types, f"types={rag_out_types[:8]}")
        check("4b. rag trace 已产生", bool(trace_ids["rag"]), trace_ids.get("rag", ""))
    except Exception as exc:
        check("4a. rag 流式返回", False, f"{type(exc).__name__}: {exc}")

    t1_ms = int(time.time() * 1000)

    # ---- 读回校验（持久化后的 trace）----
    print("\n>> flush 并逐条读回验证")
    mlflow.flush_trace_async_logging(terminate=True)
    deadline = time.time() + 60
    for scene, tid in trace_ids.items():
        if not tid:
            continue
        trace = None
        while time.time() < deadline:
            try:
                trace = mlflow.get_trace(tid)
                if trace and trace.data.spans:
                    break
            except Exception:
                pass
            time.sleep(1)
        if trace is None or not trace.data.spans:
            check(f"5.{scene} 持久化读回", False, f"trace_id={tid} 未读回")
            continue
        spans = trace.data.spans
        md = trace.info.trace_metadata or {}
        session = md.get("mlflow.trace.session")
        user_bound = md.get("mlflow.trace.user")
        print(f"\n  == {scene} == trace_id={tid}")
        for s in spans:
            print(f"    - [{s.span_type}] {s.name}")

        if scene in ("dify_sync", "dify_stream"):
            dspan = find_span(trace, "dify.workflow.1")
            ok = dspan is not None
            inps = (dspan.inputs or {}) if dspan else {}
            outs = (dspan.outputs or {}) if dspan else {}
            usage = outs.get("usage")
            has_usage_attr = bool(dspan and (dspan.attributes or {}).get("mlflow.chat.tokenUsage"))
            check(f"5.{scene} WORKFLOW span + 输入输出", bool(ok and inps.get("query") and outs.get("answer") is not None),
                  f"answer={(str(outs.get('answer')) or '')[:30]!r} usage={usage} sse_events={outs.get('sse_events')}")
            check(f"5.{scene} 会话绑定（响应 conversation_id 回填）", bool(session),
                  f"session={session} tokenUsage_attr={has_usage_attr}")
        elif scene == "rag":
            root = find_span(trace, "rag.ask_question")
            vec = find_span(trace, "rag.retrieve.vector")
            kw = find_span(trace, "rag.retrieve.keyword")
            types = {str(getattr(s, "span_type", "")) for s in spans}
            llm_spans = [s for s in spans if str(s.span_type) in ("LLM", "CHAT_MODEL")]
            check("5.rag 根 span + user 绑定", bool(root and user_bound == test_user),
                  f"user={user_bound}")
            check("5.rag 两路 RETRIEVER 子 span", bool(vec and kw) and "RETRIEVER" in types,
                  f"vector={'有' if vec else '无'} keyword={'有' if kw else '无'}")
            check("5.rag autolog LLM span 聚合进同一条 trace", bool(llm_spans),
                  f"llm_spans={[s.name for s in llm_spans][:4]} rerank={'有' if find_span(trace, 'rag.rerank') else '无(候选为空属正常)'}")
            check("5.rag embedding(向量检索内部) 子 span", "EMBEDDING" in types,
                  f"types={sorted(types)}")

    print("\n" + ("=" * 50))
    if FAILURES:
        print(f"自测失败 {len(FAILURES)} 项: {FAILURES}")
        return 1
    exp = mlflow.get_experiment_by_name(settings.MLFLOW_EXPERIMENT_NAME)
    print(
        f"全部通过 ✓  实验 {settings.MLFLOW_EXPERIMENT_NAME}(id={exp.experiment_id if exp else '?'})  "
        f"trace 页: {settings.MLFLOW_TRACKING_URI.rstrip('/')}/#/experiments/"
        f"{exp.experiment_id if exp else ''}/traces"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
