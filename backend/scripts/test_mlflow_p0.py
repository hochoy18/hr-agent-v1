#!/usr/bin/env python3
"""P0 MLflow 链路自测：autolog（langchain/openai）+ 手工 embedding span + 会话绑定，真实打 DashScope。

    uv run python scripts/test_mlflow_p0.py

验证项（对齐 P0 清单）：
  1. init_observability() 连上本地 tracking server 并开启两个 autolog；
  2. langchain ChatOpenAI（agent/llm.py 路径）→ 一条 trace，含 LLM span 与 token 计量；
  3. openai SDK 直连（LLMService.generate_response / stream_response）→ 各一条 trace；
  4. 裸 httpx embedding（LLMService.generate_embedding）→ 手工 EMBEDDING span 有 inputs/outputs；
  5. LangGraph 子图 + set_trace_context → trace 带 session_id/user/tags（会话聚合）。
读回遵循 MLflow 官方 skill：get_last_active_trace_id → flush → get_trace 校验持久化结果。
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def span_tree(trace) -> str:
    lines = []
    for s in trace.data.spans:
        lines.append(f"    - [{s.span_type}] {s.name}")
    return "\n".join(lines)


def main() -> int:
    # 场景脚本强制开启（.env 已配 true，这里兜底且明确自测意图）
    os.environ["MLFLOW_ENABLED"] = "true"

    from app.core.config import settings

    assert settings.MLFLOW_ENABLED, "settings 未读到 MLFLOW_ENABLED=true"

    from app.core.observability import init_observability, is_enabled, set_trace_context

    check("1. init_observability 初始化", init_observability() and is_enabled(),
          f"uri={settings.MLFLOW_TRACKING_URI} experiment={settings.MLFLOW_EXPERIMENT_NAME}")
    if not is_enabled():
        print("MLflow 未启用，终止"); return 1

    import mlflow

    t0_ms = int(time.time() * 1000)
    trace_ids: dict[str, str] = {}

    # ---- 2. langchain ChatOpenAI（get_chat_model 路径）----
    from app.agent.llm import get_chat_model

    print("\n>> 场景2: langchain ChatOpenAI 调用")
    t = get_chat_model().invoke("只回复两个字：收到")
    trace_ids["langchain_llm"] = mlflow.get_last_active_trace_id()
    check("2a. langchain 调用返回", bool(t.content), str(t.content)[:40])
    check("2b. langchain trace 已产生", bool(trace_ids["langchain_llm"]), trace_ids.get("langchain_llm", ""))

    # ---- 3. openai SDK 直连（LLMService）----
    from app.services.llm_service import LLMService

    svc = LLMService()

    print("\n>> 场景3: LLMService.generate_response（openai SDK autolog）")
    reply = asyncio.run(svc.generate_response("只回复两个字：收到"))
    trace_ids["openai_direct"] = mlflow.get_last_active_trace_id()
    check("3a. 直连调用返回", bool(reply), str(reply)[:40])
    check("3b. openai autolog trace 已产生", bool(trace_ids["openai_direct"]), trace_ids.get("openai_direct", ""))

    print("\n>> 场景4: LLMService.stream_response（流式）")
    chunks = []

    async def consume_stream():
        async for c in svc.stream_response("只回复两个字：收到"):
            chunks.append(c)

    asyncio.run(consume_stream())
    trace_ids["openai_stream"] = mlflow.get_last_active_trace_id()
    check("4a. 流式返回非空", bool("".join(chunks).strip()), "".join(chunks)[:40])
    check("4b. 流式 trace 已产生", bool(trace_ids["openai_stream"]), trace_ids.get("openai_stream", ""))

    # ---- 5. 手工 EMBEDDING span ----
    print("\n>> 场景5: generate_embedding（裸 httpx → 手工 span）")
    vector = asyncio.run(svc.generate_embedding("测试文本向量化"))
    trace_ids["embedding"] = mlflow.get_last_active_trace_id()
    check("5a. embedding 返回向量", bool(vector), f"dim={len(vector) if vector else 0}")
    check("5b. embedding trace 已产生", bool(trace_ids["embedding"]), trace_ids.get("embedding", ""))

    # ---- 6. LangGraph 子图 + set_trace_context 会话绑定 ----
    print("\n>> 场景6: LangGraph invoke + set_trace_context(session_id)")
    from typing import TypedDict

    from langgraph.graph import END, START, StateGraph

    class MiniState(TypedDict, total=False):
        out: str

    def mini_node(state: MiniState) -> MiniState:
        # 模拟 route_intent_node：trace 上下文内绑会话/用户/标签
        set_trace_context(session_id="conv-p0-selftest", user="user-p0-selftest",
                          tags={"route.intent": "chat", "route.source": "selftest"})
        r = get_chat_model().invoke("只回复一个字：好")
        return {"out": r.content}

    builder = StateGraph(MiniState)
    builder.add_node("mini", mini_node)
    builder.add_edge(START, "mini")
    builder.add_edge("mini", END)
    mini_graph = builder.compile()
    result = mini_graph.invoke({"out": ""})
    trace_ids["graph_session"] = mlflow.get_last_active_trace_id()
    check("6a. 图执行返回", bool(result.get("out")), str(result.get("out"))[:40])
    check("6b. graph trace 已产生", bool(trace_ids["graph_session"]), trace_ids.get("graph_session", ""))

    t1_ms = int(time.time() * 1000)

    # ---- 读回校验（持久化后的 trace，而非本地对象）----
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
            check(f"7.{scene} 持久化读回", False, f"trace_id={tid} 未读回")
            continue
        spans = trace.data.spans
        names = {s.name for s in spans}
        types = {str(getattr(s, "span_type", "")) for s in spans}
        info = trace.info
        # 3.x 实际存储位置：span 属性 mlflow.chat.tokenUsage + trace_metadata 汇总（含 cost）
        md = info.trace_metadata or {}
        tags = info.tags or {}
        has_usage = any((s.attributes or {}).get("mlflow.chat.tokenUsage") for s in spans) or "mlflow.trace.tokenUsage" in md
        session = md.get("mlflow.trace.session")
        user_bound = md.get("mlflow.trace.user")
        print(f"\n  == {scene} == trace_id={tid}")
        print(span_tree(trace))
        ok_basic = t0_ms <= info.request_time <= t1_ms + 5000
        if scene == "embedding":
            emb = next((s for s in spans if str(getattr(s, "span_type", "")) == "EMBEDDING"), None)
            ok_emb = emb is not None and emb.inputs and emb.outputs
            check(f"7.{scene} EMBEDDING span 含输入输出", bool(ok_basic and ok_emb),
                  f"inputs={emb.inputs if emb else None} dims={(emb.outputs or {}).get('dimensions') if emb else None}")
        elif scene == "graph_session":
            check(f"7.{scene} 会话/用户/路由标签绑定",
                  bool(ok_basic and session == "conv-p0-selftest" and user_bound == "user-p0-selftest"
                       and tags.get("route.intent") == "chat"),
                  f"session={session} user={user_bound} route.intent={tags.get('route.intent')} route.source={tags.get('route.source')}")
        elif scene in ("langchain_llm",):
            check(f"7.{scene} CHAT_MODEL span + token 计量", bool(ok_basic and has_usage),
                  f"types={sorted(types)} usage={md.get('mlflow.trace.tokenUsage')}")
        else:
            check(f"7.{scene} 读回 + 时间窗", bool(ok_basic),
                  f"spans={len(spans)} names={sorted(names)[:5]} usage={'mlflow.trace.tokenUsage' in md}")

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
