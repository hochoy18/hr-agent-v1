#!/usr/bin/env python3
# ⚠️ 已失活(Issue #19 / PR-2,2026-12-11):settings.MLFLOW_PROMPTS_* 与
# linkedPrompts 内部 API 已删,本脚本现跑必炸;断言的 registry 面证据已换轨
# 至 scripts/test_langfuse_p2_prompts.py。全量改写 test_langfuse_p0–p10 归
# PR-3(docs/plan-langfuse-migration.md §3),届时删除本文件。
"""T2 tracer bullet 真实环境自测:registry 解析 → trace 可见版本 → 失联回退。

    .venv/bin/python scripts/test_mlflow_p2_prompts.py

前置:本地 MLflow server 已启动,且已跑过 scripts/sync_prompts.py
并把 global.system / fragments.memory_header 晋升到 @production(见 runbook)。

验证项(对齐 Issue #3 验收标准):
  1. AC1 白名单命中 → load_prompt 走 registry,trace 根 span 的
     mlflow.linkedPrompts 属性可见 prompt 名+版本(link_to_model);
  2. AC1 补充 缓存命中(新 span)同样补记 linkedPrompts;
  3. AC2/AC1 LLMService 端到端:送进 LLM 的 system 与 registry 版本一致;
  4. AC3 registry 失联(死端口)→ 回退兜底常量 + WARNING,业务调用照常完成。
     注意:失联期间该请求自己的 trace 同样上报不了(prompt 与 trace 共用
     MLFLOW_TRACKING_URI,server 挂了都断)——这是预期行为,判据是业务不中断。
顺序纪律:读回 trace 必须在失联步骤**之前**做;flush_trace_async_logging 的
terminate=True 会永久关闭导出 processor,只能最后用一次(p0 脚本同款坑)。
"""
from __future__ import annotations

import asyncio
import logging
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


def fetch_trace(mlflow, request_id: str, timeout: float = 30.0):
    """读回持久化后的 trace(轮询容忍异步落库;flush 已在前一步完成)。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            trace = mlflow.get_trace(request_id)
            if trace and trace.data and trace.data.spans:
                return trace
        except Exception:
            pass
        time.sleep(1)
    return None


def linked_prompts_of(trace) -> str:
    return str(trace.data.spans[0].attributes.get("mlflow.linkedPrompts", ""))


def main() -> int:
    from app.core.config import settings
    from app.prompts import loader
    from app.prompts.catalog import GLOBAL_SYSTEM, GLOBAL_SYSTEM_TEXT
    from app.prompts.loader import (
        SOURCE_CACHE,
        SOURCE_REGISTRY,
        load_prompt,
        system_prompt_text,
    )

    # 打开白名单(等价 .env 里 MLFLOW_PROMPTS_ENABLED/GROUPS,不改配置文件)
    settings.MLFLOW_PROMPTS_ENABLED = True
    settings.MLFLOW_PROMPTS_GROUPS = "global,fragments"
    settings.MLFLOW_PROMPTS_ALIAS = "production"
    loader.clear_prompt_cache()

    import mlflow

    mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
    mlflow.set_experiment(f"{settings.MLFLOW_EXPERIMENT_NAME}-p2-prompts")

    # ---- 1. AC1:registry 命中 ----
    with mlflow.start_span(name="p2-registry-hit"):
        resolved = load_prompt(GLOBAL_SYSTEM)
    rid1 = mlflow.get_last_active_trace_id() or ""
    check("1a. load_prompt 走 registry", resolved.source == SOURCE_REGISTRY,
          f"source={resolved.source} version={resolved.version}")

    # ---- 2. 缓存命中(新 span) ----
    with mlflow.start_span(name="p2-cache-hit"):
        cached = load_prompt(GLOBAL_SYSTEM)
    rid2 = mlflow.get_last_active_trace_id() or ""
    check("2a. TTL 缓存命中不再走网络", cached.source == SOURCE_CACHE, f"source={cached.source}")

    # ---- 3. LLMService 端到端:system 取自 registry ----
    from app.services.llm_service import LLMService

    svc = LLMService()
    captured: list = []

    class _Msg:
        content = "ok"

    class _Choice:
        message = _Msg()

    class _Resp:
        choices = [_Choice()]

    class _Completions:
        async def create(self, **kwargs):
            captured.append(kwargs)
            return _Resp()

    class _Chat:
        completions = _Completions()

    svc.client.chat = _Chat()  # 替身:不发真实 LLM 请求,只验 messages 组装
    loader.clear_prompt_cache()
    with mlflow.start_span(name="p2-llmservice"):
        asyncio.run(svc.generate_response("你好"))
    sent = captured[0]["messages"][0]
    check("3. LLMService 的 system 与 registry 版本一致",
          sent == {"role": "system", "content": GLOBAL_SYSTEM_TEXT},
          f"len={len(sent['content'])}(registry v{resolved.version} 内容=事实源,未漂移)")

    # ---- 读回 trace(必须在失联步骤之前;不 terminate) ----
    print("\n>> flush 并读回 trace")
    mlflow.flush_trace_async_logging()

    t1 = fetch_trace(mlflow, rid1)
    linked = linked_prompts_of(t1) if t1 else ""
    check("1b. trace 可见 prompt 版本(link_to_model)",
          t1 is not None and "global.system" in linked and str(resolved.version) in linked,
          linked[:120])

    t2 = fetch_trace(mlflow, rid2)
    linked2 = linked_prompts_of(t2) if t2 else ""
    check("2b. 缓存命中路径 trace 同样带版本",
          t2 is not None and "global.system" in linked2 and str(cached.version) in linked2,
          linked2[:120])

    # ---- 4. AC3:registry 失联 → 回退 + WARNING,业务不中断 ----
    warnings: list = []

    class _Grab(logging.Handler):
        def emit(self, record):
            warnings.append(record.getMessage())

    handler = _Grab(level=logging.WARNING)
    logging.getLogger("app.prompts.loader").addHandler(handler)
    original_uri = settings.MLFLOW_TRACKING_URI
    try:
        settings.MLFLOW_TRACKING_URI = "http://127.0.0.1:59999"  # 死端口
        loader.clear_prompt_cache()
        loader._tracking_uri_set = False  # 复位"已指向 server"标记,强制重新 set_tracking_uri
        text = system_prompt_text(GLOBAL_SYSTEM)
        r3 = load_prompt(GLOBAL_SYSTEM)
        check("4a. 失联回退兜底常量,不抛错",
              text == GLOBAL_SYSTEM_TEXT and r3.source == "fallback",
              f"source={r3.source}")
        check("4b. 回退打了 WARNING",
              any("回退" in w and "global.system" in w for w in warnings),
              warnings[0][:110] if warnings else "(无 WARNING 日志)")
        # 业务调用照常完成:失联解析 → 兜底 → 发给 LLM → 正常返回
        captured.clear()
        reply = asyncio.run(svc.generate_response("失联后还能聊吗"))
        check("4c. 失联后业务调用照常完成(请求不中断)",
              reply == "ok" and captured and captured[0]["messages"][0]["content"] == GLOBAL_SYSTEM_TEXT)
    finally:
        logging.getLogger("app.prompts.loader").removeHandler(handler)
        settings.MLFLOW_TRACKING_URI = original_uri
        loader.clear_prompt_cache()
        loader._tracking_uri_set = False
        mlflow.set_tracking_uri(original_uri)  # loader 把全局 URI 设过死端口,还原
        mlflow.flush_trace_async_logging(terminate=True)  # 最后统一导出+关闭

    print(f"\nUI: {original_uri}")
    if FAILURES:
        print(f"FAILED {len(FAILURES)}: {FAILURES}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
