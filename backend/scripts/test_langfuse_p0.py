#!/usr/bin/env python3
"""P0 Langfuse 链路自测:handler 接线 + 手工 span + 会话绑定 + 脱敏,真实打 DashScope。

    .venv/bin/python scripts/test_langfuse_p0.py

验证项(Issue #18 门面换轨):
  1. init_observability() 连上 Langfuse 云(auth_check)且门面启用;
  2. langchain ChatOpenAI 挂 tracing_config → GENERATION observation + token 计量
     + trace_name(langfuse_trace_name)生效;
  3. LLMService.generate_response(裸 openai → traced_generation)→ generation 带 usage;
  4. LLMService.stream_response → 流式 generation,终止块 usage 捕获;
  5. LLMService.generate_embedding → EMBEDDING observation 含输入输出(维度/预览);
  6. LangGraph mini 图 + 节点内 set_trace_context → session/user/tags 中途绑上
     (route.intent 标签在 v2 metrics 可见);
  7. 脱敏:span 输入里的手机/邮箱,读回应为打码形状(mask_otel_spans 生效)。
读回一律走平台 REST(SDK api.observations.get_many + v2 metrics),不查本地对象。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(BACKEND_ROOT / "scripts"))

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
os.environ.setdefault("LANGFUSE_ENABLED", "true")

FAILURES: list[str] = []
RUN = f"p0-{int(time.time())}"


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

    from app.core.observability import (
        get_client, init_observability, is_enabled, set_trace_context,
        traced_span, tracing_config,
    )
    from langfuse_readback import by_name, obj, tags_for, trace_names, wait_for_rows

    ok = init_observability()
    check("1. init_observability 初始化(auth_check)", ok and is_enabled(),
          f"base_url={settings.LANGFUSE_BASE_URL} env={settings.LANGFUSE_ENVIRONMENT}")
    if not is_enabled():
        print("Langfuse 未启用,终止")
        return 1
    client = get_client()
    sid = {k: f"{RUN}-{k}" for k in ("lc", "direct", "stream", "emb", "graph", "mask")}

    # ---- 2. langchain ChatOpenAI(tracing_config 挂 handler)----
    from app.agent.llm import get_chat_model

    print("\n>> 场景2: langchain ChatOpenAI + tracing_config")
    t = get_chat_model().invoke(
        "只回复两个字:收到",
        config=tracing_config(session_id=sid["lc"], user="user-p0", trace_name="p0.langchain"),
    )
    check("2a. langchain 调用返回", bool(t.content), str(t.content)[:40])

    # ---- 3. LLMService.generate_response(裸 openai → traced_generation)----
    from app.services.llm_service import LLMService

    svc = LLMService()
    print("\n>> 场景3: LLMService.generate_response")
    with traced_span("p0.entry", "CHAIN", inputs={"q": 1}, session_id=sid["direct"], user="user-p0"):
        reply = asyncio.run(svc.generate_response("只回复两个字:收到"))
    check("3a. 直连调用返回", bool(reply), str(reply)[:40])

    # ---- 4. stream_response ----
    print("\n>> 场景4: LLMService.stream_response")
    chunks: list[str] = []

    async def consume_stream():
        async for c in svc.stream_response("只回复两个字:收到"):
            chunks.append(c)

    with traced_span("p0.entry", "CHAIN", inputs={"q": 2}, session_id=sid["stream"], user="user-p0"):
        asyncio.run(consume_stream())
    check("4a. 流式返回非空", bool("".join(chunks).strip()), "".join(chunks)[:40])

    # ---- 5. embedding ----
    print("\n>> 场景5: generate_embedding(手工 EMBEDDING observation)")
    with traced_span("p0.entry", "CHAIN", inputs={"q": 3}, session_id=sid["emb"], user="user-p0"):
        vector = asyncio.run(svc.generate_embedding("测试文本向量化"))
    check("5a. embedding 返回向量", bool(vector), f"dim={len(vector) if vector else 0}")

    # ---- 6. LangGraph mini 图 + set_trace_context ----
    # session/user/trace_name 在 graph.invoke(handler 的链根)绑——handler 只在
    # on_chain_start(parent_run_id=None)做 propagate_attributes;节点内 set_trace_context
    # 验证中途补 tags(写当前活跃 langfuse span)。
    print("\n>> 场景6: LangGraph invoke + 节点内 set_trace_context")
    from typing import TypedDict

    from langgraph.graph import END, START, StateGraph

    class MiniState(TypedDict, total=False):
        out: str

    def mini_node(state: MiniState) -> MiniState:
        set_trace_context(tags={"route.intent": "chat", "route.source": "selftest"})
        r = get_chat_model().invoke("只回复一个字:好", config=tracing_config())
        return {"out": r.content}

    builder = StateGraph(MiniState)
    builder.add_node("mini", mini_node)
    builder.add_edge(START, "mini")
    builder.add_edge("mini", END)
    mini_graph = builder.compile()
    result = mini_graph.invoke(
        {"out": ""},
        config=tracing_config(session_id=sid["graph"], user="user-p0-selftest",
                              trace_name="p0.graph"),
    )
    check("6a. 图执行返回", bool(result.get("out")), str(result.get("out"))[:40])

    # ---- 7. 脱敏哨兵(线上)----
    print("\n>> 场景7: mask_otel_spans 线上生效")
    PHONE, MAIL = "13800001111", "probe.p0@example.org"
    with traced_span(
        "p0.mask", "CHAIN",
        inputs={"question": f"联系我 {PHONE} 或 {MAIL}"},
        session_id=sid["mask"], user="user-p0",
    ):
        pass
    client.flush()

    # ---- 读回校验(平台 REST)----
    print("\n>> flush 并逐场景读回验证")
    deadline_rows: dict[str, list] = {}
    for scene in ("lc", "direct", "stream", "emb", "graph", "mask"):
        rows = wait_for_rows(client, session_id=sid[scene])
        deadline_rows[scene] = rows
        print(f"\n  == {scene} == session={sid[scene]} rows={len(rows)}")
        dump_rows(rows)
        if not rows:
            check(f"8.{scene} 持久化读回", False, "无 observation 行")

    rows = deadline_rows["lc"]
    gen = by_name(rows, "ChatOpenAI")
    usage = (gen or {}).get("usage_details") or {}
    check("8.lc GENERATION + token 计量",
          bool(gen) and str((gen or {}).get("type")) == "GENERATION" and usage.get("total", 0) > 0,
          f"type={(gen or {}).get('type')} usage={usage} cost={(gen or {}).get('total_cost')}")
    check("8.lc session/user 绑行",
          bool(rows) and rows[0].get("session_id") == sid["lc"] and rows[0].get("user_id") == "user-p0",
          f"session={rows[0].get('session_id') if rows else None} user={rows[0].get('user_id') if rows else None}")
    # 裸 LLM invoke 无链根:trace_name 只进 observation metadata(traceName=根 observation 名);
    # 链根场景(trace_name 生效)由 graph 校验覆盖。
    md_blob = json.dumps((gen or {}).get("metadata"), ensure_ascii=False)
    check("8.lc trace_name 进 metadata", "p0.langchain" in md_blob,
          f"metadata head={md_blob[:120]}")

    rows = deadline_rows["direct"]
    gen = by_name(rows, "llm.generate_response")
    dout = obj((gen or {}).get("output"))
    check("8.direct traced_generation + usage + 输出",
          bool(gen) and str(gen.get("type")) == "GENERATION"
          and (gen.get("usage_details") or {}).get("total", 0) > 0
          and bool(dout.get("content") or dout.get("_raw") or dout.get("_value")),
          f"usage={(gen or {}).get('usage_details')} out={str((gen or {}).get('output'))[:60]}")

    rows = deadline_rows["stream"]
    gen = by_name(rows, "llm.stream_response")
    sout = obj((gen or {}).get("output"))
    check("8.stream generation + 终止块 usage + 聚合输出",
          bool(gen) and (gen.get("usage_details") or {}).get("total", 0) > 0
          and bool(sout.get("content") or sout.get("_raw") or sout.get("_value")),
          f"usage={(gen or {}).get('usage_details')} out={str((gen or {}).get('output'))[:60]}")

    rows = deadline_rows["emb"]
    emb = by_name(rows, "generate_embedding")
    out = obj((emb or {}).get("output"))
    check("8.emb EMBEDDING 类型 + 输入输出",
          bool(emb) and str(emb.get("type")) == "EMBEDDING" and out.get("dimensions", 0) > 0
          and bool(emb.get("input")),
          f"type={(emb or {}).get('type')} dims={out.get('dimensions')}")

    rows = deadline_rows["graph"]
    g_user = {r.get("user_id") for r in rows}
    g_sess = {r.get("session_id") for r in rows}
    try:
        g_tags = tags_for(client, sid["graph"])
    except Exception as exc:
        g_tags = []
        print(f"    tags metrics 异常: {exc}")
    check("8.graph 节点中途绑 session/user",
          sid["graph"] in g_sess and "user-p0-selftest" in g_user,
          f"sessions={g_sess} users={g_user}")
    check("8.graph route 标签落 trace",
          "route.intent=chat" in g_tags and "route.source=selftest" in g_tags,
          f"tags={g_tags}")
    try:
        g_names = [n for n in trace_names(client, sid["graph"]) if n]
        check("8.graph 链根 trace_name 生效", "p0.graph" in g_names, f"traceName={g_names}")
    except Exception as exc:
        check("8.graph 链根 trace_name 生效", False, f"metrics 查询异常 {exc}")
    check("8.graph GENERATION 子代存在", any(str(r.get("type")) == "GENERATION" for r in rows),
          f"types={sorted({str(r.get('type')) for r in rows})}")

    rows = deadline_rows["mask"]
    blob = json.dumps([r.get("input") for r in rows], ensure_ascii=False)
    check("8.mask 手机/邮箱读回已打码",
          bool(rows) and PHONE not in blob and MAIL not in blob
          and ("[已脱敏:手机号]" in blob and "[已脱敏:邮箱]" in blob),
          f"input head={blob[:120]}")

    print("\n" + ("=" * 50))
    if FAILURES:
        print(f"自测失败 {len(FAILURES)} 项: {FAILURES}")
        print(f"平台核对: {settings.LANGFUSE_BASE_URL}/project/<id>/traces?session={RUN}")
        return 1
    print(
        f"全部通过 ✓  environment={settings.LANGFUSE_ENVIRONMENT}  run={RUN}\n"
        f"平台核对: {settings.LANGFUSE_BASE_URL} (Sessions 过滤 {RUN})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
