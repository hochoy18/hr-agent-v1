#!/usr/bin/env python3
"""P1 Langfuse 链路自测:Dify 工作流(blocking/streaming)+ RAG 全链路,真实打 Dify/DashScope。

    .venv/bin/python scripts/test_langfuse_p1.py

验证项(Issue #18 门面换轨,对齐旧 P1 清单):
  1. init_observability() 连上 Langfuse 云;
  2. DifyService.call_workflow_sync → dify.workflow.N(SPAN)挂 session=入参会话锚点,
     inputs.query / outputs.answer / usage / tags dify.mode=blocking 齐;
  3. DifyService.call_workflow_stream → 旁路聚合:outputs.answer 非空、sse_events>0、
     tags dify.mode=streaming;
  4. RAGService.ask_question_stream → 一次请求聚成一条 trace:
     根 rag.ask_question + rag.retrieve.vector/keyword(RETRIEVER)
     + generate_embedding(EMBEDDING,手工包) + GENERATION(langchain handler)
     + user/environment 全行落值;
  5. 读回一律平台 REST(observations.get_many + v2 metrics),不查本地对象。
前置:MLflow gateway 起着(Dify 走 nginx.docker.orb.local 时需 dify 容器在跑)、
pg16_vector 起着、.env 有 LANGFUSE_* 且 LANGFUSE_ENABLED=true。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(BACKEND_ROOT / "scripts"))

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
os.environ.setdefault("LANGFUSE_ENABLED", "true")

FAILURES: list[str] = []
RUN = f"p1-{int(time.time())}"


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def dump_rows(rows) -> None:
    for r in rows:
        print(f"    - [{r.get('type')}] {r.get('name')} "
              f"usage={r.get('usage_details')} parent={bool(r.get('parent_observation_id'))}")


def main() -> int:
    from app.core.config import settings

    assert settings.LANGFUSE_ENABLED, "settings 未读到 LANGFUSE_ENABLED=true(.env)"

    from app.core.observability import get_client, init_observability, is_enabled
    from langfuse_readback import (
        by_name, has_parent_chain, obj, tags_for, wait_for_rows,
    )

    check("1. init_observability 初始化", init_observability() and is_enabled(),
          f"base_url={settings.LANGFUSE_BASE_URL} env={settings.LANGFUSE_ENVIRONMENT}")
    if not is_enabled():
        print("Langfuse 未启用,终止")
        return 1
    client = get_client()

    # Dify 新会话不传 conversation_id(传了反而 404 Conversation Not Exists);
    # 读回锚点 = 装饰器从响应回填的 conversation_id,这里从返回/chunk 里同步提取
    sid_sync = sid_stream = None
    test_user = str(uuid.uuid4())

    # ---- 2. Dify blocking ----
    from app.services.dify_service import DifyService

    svc = DifyService()
    print("\n>> 场景2: DifyService.call_workflow_sync")
    dify_sync_ok = False
    try:
        resp = asyncio.run(svc.call_workflow_sync(
            workflow_type=1,
            query="只回复两个字:收到",
            additional_inputs={"task": "langfuse-p1-selftest"},
        ))
        dify_sync_ok = isinstance(resp, dict) and bool(resp)
        if dify_sync_ok:
            sid_sync = resp.get("conversation_id")
        check("2a. blocking 返回", dify_sync_ok,
              f"conv={sid_sync} keys={sorted(resp.keys())[:6] if isinstance(resp, dict) else ''}")
    except Exception as exc:
        check("2a. blocking 返回", False, f"{type(exc).__name__}: {str(exc)[:160]}")

    # ---- 3. Dify streaming ----
    print("\n>> 场景3: DifyService.call_workflow_stream")
    dify_stream_ok = False
    raw_chunks: list[str] = []

    async def consume_dify_stream():
        async for c in svc.call_workflow_stream(
            workflow_type=1,
            query="只回复两个字:收到",
            additional_inputs={"task": "langfuse-p1-selftest"},
        ):
            raw_chunks.append(c if isinstance(c, str) else json.dumps(c, ensure_ascii=False))

    try:
        asyncio.run(consume_dify_stream())
        dify_stream_ok = bool("".join(raw_chunks).strip())
        for c in raw_chunks:
            try:
                sid_stream = json.loads(c).get("conversation_id") or sid_stream
            except (json.JSONDecodeError, ValueError, AttributeError):
                continue
        check("3a. stream 透传非空", dify_stream_ok, f"chunks={len(raw_chunks)} conv={sid_stream}")
    except Exception as exc:
        check("3a. stream 透传非空", False, f"{type(exc).__name__}: {str(exc)[:160]}")

    # ---- 4. RAG 全链路 ----
    print("\n>> 场景4: RAGService.ask_question_stream(一条 trace 聚合检索+生成)")
    from app.core.database import AsyncSessionLocal
    from app.services.rag_service import RAGService

    rag_events: list[str] = []

    async def consume_rag():
        async with AsyncSessionLocal() as db:
            rag = RAGService(db)
            async for chunk in rag.ask_question_stream(
                question="公司新员工试用期考勤制度是什么",
                user_id=test_user,
            ):
                rag_events.append(str(chunk.get("type")) if isinstance(chunk, dict) else "?")

    try:
        asyncio.run(consume_rag())
        check("4a. rag 流式返回", "start" in rag_events, f"types={rag_events[:8]}")
    except Exception as exc:
        check("4a. rag 流式返回", False, f"{type(exc).__name__}: {exc}")

    # ---- 读回校验(平台 REST)----
    print("\n>> flush 并逐场景读回验证")
    client.flush()
    if dify_sync_ok:
        check("2b. 响应带 conversation_id(session 回填锚点)", bool(sid_sync), str(sid_sync))
    if dify_stream_ok:
        check("3b. SSE 带 conversation_id(session 回填锚点)", bool(sid_stream), str(sid_stream))
    scenes: dict[str, list] = {}
    if dify_sync_ok and sid_sync:
        scenes["dify_sync"] = wait_for_rows(client, session_id=sid_sync)
    if dify_stream_ok and sid_stream:
        scenes["dify_stream"] = wait_for_rows(client, session_id=sid_stream)
    if "start" in rag_events:
        # 根 span 最后 end,按"根行出现"等待而非行数
        scenes["rag"] = wait_for_rows(
            client, user_id=test_user, min_rows=3,
            predicate=lambda rs: by_name(rs, "rag.ask_question") is not None,
        )
    for scene, rows in scenes.items():
        print(f"\n  == {scene} == rows={len(rows)}")
        dump_rows(rows)

    if dify_sync_ok and sid_sync:
        rows = scenes["dify_sync"]
        w = by_name(rows, "dify.workflow.1")
        inp = obj((w or {}).get("input"))
        out = obj((w or {}).get("output"))
        ud = (w or {}).get("usage_details") or {}
        check("5.dify_sync WORKFLOW span + 输入输出",
              bool(w) and str(w.get("type")) == "SPAN"
              and bool(inp.get("query")) and out.get("answer") is not None,
              f"type={(w or {}).get('type')} answer={str(out.get('answer'))[:30]!r} usage={ud}")
        check("5.dify_sync session 锚点 + blocking 标签",
              bool(rows) and rows[0].get("session_id") == sid_sync
              and "dify.mode=blocking" in tags_for(client, sid_sync),
              f"session={rows[0].get('session_id') if rows else None}")

    if dify_stream_ok and sid_stream:
        rows = scenes["dify_stream"]
        w = by_name(rows, "dify.workflow.1")
        out = obj((w or {}).get("output"))
        check("5.dify_stream 旁路聚合 answer + sse_events>0",
              bool(w) and bool(out.get("answer")) and (out.get("sse_events") or 0) > 0,
              f"answer={str(out.get('answer'))[:30]!r} sse_events={out.get('sse_events')} "
              f"usage={(w or {}).get('usage_details')}")
        check("5.dify_stream streaming 标签",
              bool(rows) and "dify.mode=streaming" in tags_for(client, sid_stream),
              f"tags={tags_for(client, sid_stream) if rows else []}")

    if "start" in rag_events:
        rows = scenes["rag"]
        root = by_name(rows, "rag.ask_question")
        vec = by_name(rows, "rag.retrieve.vector")
        kw = by_name(rows, "rag.retrieve.keyword")
        emb = by_name(rows, "generate_embedding")
        types = {str(r.get("type")) for r in rows}
        rout = obj((root or {}).get("output"))
        check("5.rag 根 span + user/environment 全行落值",
              bool(root) and all(r.get("user_id") == test_user for r in rows)
              and all(r.get("environment") == settings.LANGFUSE_ENVIRONMENT for r in rows)
              and bool(rout.get("answer")),
              f"users={{{', '.join(sorted({str(r.get('user_id'))[:8] for r in rows}))}}} "
              f"env={sorted({str(r.get('environment')) for r in rows})} "
              f"answer_chars={rout.get('answer_chars')}")
        check("5.rag 两路 RETRIEVER 子 span(挂在根下)",
              bool(vec and kw) and "RETRIEVER" in types
              and has_parent_chain(rows, "rag.ask_question", "rag.retrieve.vector"),
              f"vector={'有' if vec else '无'} keyword={'有' if kw else '无'} types={sorted(types)}")
        check("5.rag EMBEDDING 子 span(手工包)",
              bool(emb) and str(emb.get("type")) == "EMBEDDING",
              f"type={(emb or {}).get('type')} out={str((emb or {}).get('output'))[:60]}")
        check("5.rag GENERATION 子代存在(handler 接根)",
              "GENERATION" in types,
              f"types={sorted(types)} rerank={'有' if by_name(rows, 'rag.rerank') else '无(候选为空/未启用属正常)'}")

    print("\n" + ("=" * 50))
    anchors = f"dify_sessions=({sid_sync}, {sid_stream}) rag_user={test_user}"
    if FAILURES:
        print(f"自测失败 {len(FAILURES)} 项: {FAILURES}")
        print(f"平台核对: {settings.LANGFUSE_BASE_URL}  {anchors}")
        return 1
    print(
        f"全部通过 ✓  environment={settings.LANGFUSE_ENVIRONMENT}  run={RUN}\n"
        f"平台核对: {settings.LANGFUSE_BASE_URL}  {anchors}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
