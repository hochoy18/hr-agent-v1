#!/usr/bin/env python3
# ⚠️ 已失活(Issue #19 / PR-2,2026-12-11):settings.MLFLOW_PROMPTS_* 与
# linkedPrompts 内部 API 已删,本脚本现跑必炸;断言的 registry 面证据已换轨
# 至 scripts/test_langfuse_p2_prompts.py。全量改写 test_langfuse_p0–p10 归
# PR-3(docs/plan-langfuse-migration.md §3),届时删除本文件。
"""T4 知识库问答链真实环境自测 + 单分组回滚演练(Issue #5)。

    .venv/bin/python scripts/test_mlflow_p4_rag_chain.py

前置:本地 MLflow server 已启动(见 docs/runbook-mlflow.md;本脚本自己会跑
sync + 晋升,无需预跑 sync_prompts.py)。

验证项(对齐 Issue #5 验收标准):
  0. sync(幂等)→ rag 四名字(连同既有 global/fragments/router/chat)@production
     晋升;脚本内晋升/回滚 = runbook §四 人工纪律的演练等价物,仅限自测环境;
  1. AC1 白名单含 rag 时,四段(KB 分类/查询改写/KB 回答/闲聊变体)在**开启态**
     渲染与迁移前逐字节一致(registry 内容=事实源,双保险;关闭态判据在
     prompt_render_diff 的 `rag.*` 四键 20/20);
  2. AC2 查询改写开关:KB_QUERY_ENHANCE_ENABLED=false 时零解析零模型调用
     (白名单开着也一样短路),=true 时走 registry 渲染;
  3. AC1 trace 根 span 的 linkedPrompts 可见四个 rag 版本号;
  4. AC3 两级回滚都演在 rag 分组上,且**其他已启用分组不受影响**:
     a. 别名移动:rag.answer 注册临时标记版本→晋升→TTL 自然到期解析到新文案→
        @production 指回旧版(不发版、不重启);同窗口内 chat/router 仍解析自
        registry 且字节=事实源;演练版本删除,终态与 Git 事实源一致;
     b. 白名单移出:MLFLOW_PROMPTS_GROUPS 去掉 rag → rag 四名字零网络回兜底,
        其余分组照走 registry(分组=启用/回滚最小单位)。
顺序纪律(p2/p3 同款):读回 trace 在演练改 registry **之前**;
flush_trace_async_logging(terminate=True) 只在最后用一次。
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

FAILURES: list[str] = []

Q = "新员工入职一年有几天年假?"
# 与 prompt_render_diff 的 RAG_* 同输入:两把尺子量同一段渲染
HISTORY = [
    {"role": "user", "content": "公司假期政策是什么"},
    {"role": "system", "content": "此条仅改写链可见"},
    {"role": "assistant", "content": "有年假和调休"},
]
DOCS_TEXT = ["年假：入职满一年享有5天年假", "调休：加班可按1:1折算调休"]
CTX = "\n\n".join(DOCS_TEXT)
MEM = "用户: 帮我生成JD\n助手: 好的，已完成"
MSG = "写一封面试邀约邮件"
RAG_NAMES = ["rag.answer", "rag.general_answer", "rag.kb_routing", "rag.query_enhance"]
ALL_NAMES = [
    "global.system", "fragments.memory_header", "router.react_decision",
    "chat.answer_with_memory", *RAG_NAMES,
]


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def fetch_trace(mlflow, request_id: str, timeout: float = 30.0):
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


def fill(template: str, **kw) -> str:
    for k, v in kw.items():
        template = template.replace("{{%s}}" % k, str(v))
    return template


def msg_seq(messages) -> str:
    return "\u0001".join(f"{m.type}\u0002{m.content}" for m in messages)


def main() -> int:
    from app.core.config import settings
    from app.prompts import loader
    from app.prompts.catalog import (
        CHAT_ANSWER_WITH_MEMORY,
        CHAT_ANSWER_WITH_MEMORY_TEXT,
        FRAGMENTS_MEMORY_HEADER,
        GLOBAL_SYSTEM,
        RAG_ANSWER,
        RAG_ANSWER_SYSTEM,
        RAG_GENERAL_ANSWER,
        RAG_GENERAL_ANSWER_SYSTEM,
        RAG_KB_ROUTING,
        RAG_KB_ROUTING_TEXT,
        RAG_QUERY_ENHANCE,
        RAG_QUERY_ENHANCE_SYSTEM,
        RAG_QUERY_ENHANCE_USER,
        ROUTER_REACT_DECISION,
    )
    from app.prompts.fragments import MEMORY_HEADER, build_memory_section
    from app.prompts.loader import SOURCE_FALLBACK, load_prompt

    # 白名单:五分组全开(rag 本批新入,其余四组是"其他已启用分组"的对照面)
    settings.MLFLOW_PROMPTS_ENABLED = True
    settings.MLFLOW_PROMPTS_GROUPS = "global,fragments,router,chat,rag"
    settings.MLFLOW_PROMPTS_ALIAS = "production"
    settings.KB_QUERY_ENHANCE_ENABLED = True
    loader.clear_prompt_cache()

    import mlflow
    import mlflow.genai
    from langchain_core.documents import Document as LCDoc
    from mlflow.tracking import MlflowClient

    from app.services.rag_service import RAGService

    mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
    mlflow.set_experiment(f"{settings.MLFLOW_EXPERIMENT_NAME}-p4-rag")
    loader._tracking_uri_set = True  # 脚本已设 URI+实验,防 loader 首取数切走活跃实验
    client = MlflowClient()
    rag = object.__new__(RAGService)  # 四接缝是纯渲染,不需要 __init__ 的 LLM/存储
    docs = [LCDoc(page_content=t, metadata={"document_id": f"d{i}"}) for i, t in enumerate(DOCS_TEXT)]

    # ---- 0. sync + 晋升(人工动作的脚本化,判据:幂等 + 名字齐) ----
    from app.prompts.sync import run_sync

    actions = run_sync(names=ALL_NAMES)
    registered = [a.name for a in actions if a.action == "register"]
    for a in actions:
        print(f"  sync: [{a.action}] {a.name} v{a.version} {a.reason}")
    rerun = run_sync(names=ALL_NAMES, dry_run=True)
    check("0a. sync 幂等(同步后 dry-run 重跑 = 全 skip,零新版本)",
          all(a.action == "skip" for a in rerun),
          f"首跑新注册: {registered or '无'};重跑计划: " + ", ".join(f"{a.name}:{a.action}" for a in rerun))
    promoted = {}
    for n in ALL_NAMES:
        pv = mlflow.genai.load_prompt(n)
        mlflow.genai.set_prompt_alias(n, "production", int(pv.version))
        promoted[n] = int(pv.version)
    print("  @production:", promoted)

    # ---- 1. AC1 开启态四段 = 迁移前字节 + 解析自 registry ----
    loader.clear_prompt_cache()  # 让四名字在 span 内都走 registry(link_to_model 写版本)
    with mlflow.start_span(name="p4-rag-chain"):
        routing_text = rag._kb_routing_prompt(Q)
        enhance_msgs = rag._query_enhance_messages(Q, HISTORY)
        answer_msgs = rag._kb_answer_messages(docs, HISTORY, Q)
        general_msgs = rag._general_chat_messages(HISTORY, Q)
        # chat 宿主同 span 内解析,给第 2/4 节对照
        from app.agent.chains.core import _AgentServiceCoreMixin

        core = object.__new__(_AgentServiceCoreMixin)
        chat_prompt = core._build_memory_augmented_prompt(MSG, MEM)
        resolved = {n: load_prompt(n) for n in RAG_NAMES}
    rid = mlflow.get_last_active_trace_id() or ""

    expected_routing = fill(RAG_KB_ROUTING_TEXT, question=Q)
    expected_enhance = "\u0001".join([
        f"system\u0002{RAG_QUERY_ENHANCE_SYSTEM}",
        *("human\x02公司假期政策是什么", "system\x02此条仅改写链可见", "ai\x02有年假和调休"),
        f"human\u0002{fill(RAG_QUERY_ENHANCE_USER, question=Q)}",
    ])
    expected_answer = "\u0001".join([
        f"system\u0002{fill(RAG_ANSWER_SYSTEM, context=CTX, question=Q)}",
        "human\u0002公司假期政策是什么",
        "ai\u0002有年假和调休",
        f"human\u0002{Q}",
    ])
    expected_general = "\u0001".join([
        f"system\u0002{RAG_GENERAL_ANSWER_SYSTEM}",
        "human\u0002公司假期政策是什么",
        "ai\u0002有年假和调休",
        f"human\u0002{Q}",
    ])
    for n, cond in [
        (RAG_KB_ROUTING, routing_text == expected_routing),
        (RAG_QUERY_ENHANCE, msg_seq(enhance_msgs) == expected_enhance),
        (RAG_ANSWER, msg_seq(answer_msgs) == expected_answer),
        (RAG_GENERAL_ANSWER, msg_seq(general_msgs) == expected_general),
    ]:
        r = resolved[n]
        check(f"1. AC1 {n} 开启态解析自 registry 且渲染=迁移前字节",
              cond and r.source != SOURCE_FALLBACK and r.version == promoted[n],
              f"source={r.source} v{r.version}")
    # MessagesPlaceholder 时代语义对照:历史 dict 直转(system 条目进改写链、跳过于生成链)
    check("1b. 改写链历史含 system 条目、生成链跳过(role→type 与迁移前一致)",
          [m.type for m in enhance_msgs] == ["system", "human", "system", "ai", "human"]
          and [m.type for m in answer_msgs] == ["system", "human", "ai", "human"])

    # ---- 2. AC2 registry 模板=占位符预览,渲染成品无残留 ----
    for n, rendered, slot in [
        (RAG_ANSWER, answer_msgs[0].content, "{{context}}"),
        (RAG_QUERY_ENHANCE, msg_seq(enhance_msgs), "{{question}}"),
    ]:
        registry_template = str(mlflow.genai.load_prompt(f"prompts:/{n}@production").template)
        check(f"2a. {n}: registry 模板含 {slot}(UI 预览=占位符),渲染成品无 {{{{ 残留",
              slot in registry_template and "{{" not in rendered)
    enh_registry = str(mlflow.genai.load_prompt(f"prompts:/{RAG_QUERY_ENHANCE}@production").template)
    check("2b. 改写器 JSON 示例在 registry 里即单花括号字面(loader 不做转义还原)",
          '{"rewritten_query"' in enh_registry and '{{"rewritten' not in enh_registry)

    # AC2 开关面(真实环境):关 → 零解析零模型调用;开 → registry 渲染(第 1 节已证)
    real_fetch = loader._fetch_from_registry
    fetches: list[str] = []
    loader._fetch_from_registry = lambda name, alias: (fetches.append(name), real_fetch(name, alias))[1]
    try:
        settings.KB_QUERY_ENHANCE_ENABLED = False
        out_off = rag._enhance_query_for_kb(Q, HISTORY)
        check("2c. AC2 开关关:回原问句且 rag.query_enhance 零解析(白名单开着也短路)",
              out_off == {"rewritten_query": Q, "expanded_keywords": []}
              and RAG_QUERY_ENHANCE not in fetches,
              f"窗口期解析请求: {fetches or '无'}")
    finally:
        settings.KB_QUERY_ENHANCE_ENABLED = True
        loader._fetch_from_registry = real_fetch

    # ---- 读回 trace(必须在演练改 registry 之前) ----
    print("\n>> flush 并读回 trace")
    mlflow.flush_trace_async_logging()
    trace = fetch_trace(mlflow, rid)
    linked = str(trace.data.spans[0].attributes.get("mlflow.linkedPrompts", "")) if trace else ""
    check("3. trace 可见 rag 四名字版本(link_to_model)",
          all(n in linked for n in RAG_NAMES)
          and str(resolved[RAG_ANSWER].version) in linked,
          linked[:150])

    # ---- 4a. AC3 别名移动演练 @ rag.answer,同窗口其他分组不受影响 ----
    drill_system = RAG_ANSWER_SYSTEM.replace(
        "你是一个智能助手", "【回滚演练标记】你是一个智能助手"
    )
    drill_pv = mlflow.genai.register_prompt(
        name=RAG_ANSWER,
        template=[{"role": "system", "content": drill_system},
                  {"role": "user", "content": "{{question}}"}],
        commit_message="T4 回滚演练临时版本(演练后删除)",
        tags={"note": "rollback-drill", "git_sha": "DRILL-NOT-FROM-GIT"},
    )
    drill_version = int(drill_pv.version)
    old_version = promoted[RAG_ANSWER]
    settings.MLFLOW_PROMPTS_CACHE_TTL_SECONDS = 5  # 自然到期观察(生产 60s=最迟 60s)

    def wait_for_version(name: str, target: int):
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < 30:
            r = load_prompt(name)
            if r.version == target:
                return time.perf_counter() - t0
            time.sleep(0.2)
        return None

    loader.clear_prompt_cache()
    load_prompt(RAG_ANSWER)  # 回温旧版本,模拟在跑的请求流
    mlflow.genai.set_prompt_alias(RAG_ANSWER, "production", drill_version)
    seen_new = wait_for_version(RAG_ANSWER, drill_version)
    marked_msgs = rag._kb_answer_messages(docs, [], Q)
    router_mid = load_prompt(ROUTER_REACT_DECISION)
    chat_mid = core._build_memory_augmented_prompt(MSG, MEM)
    check("4a. rag.answer 晋升标记版本,秒级生效(不发版、不重启、不重编译)",
          seen_new is not None and marked_msgs[0].content.startswith("【回滚演练标记】"),
          f"v{old_version}→v{drill_version} 生效 {seen_new:.1f}s" if seen_new else "30s 内未生效")
    expected_chat = fill(
        CHAT_ANSWER_WITH_MEMORY_TEXT, memory_section=build_memory_section(MEM), message=MSG
    )
    check("4b. AC3 同窗口其他已启用分组不受影响(router/chat 照走 registry,字节=事实源)",
          router_mid.source != SOURCE_FALLBACK
          and router_mid.version == promoted[ROUTER_REACT_DECISION]
          and chat_mid == expected_chat and "【回滚演练标记】" not in chat_mid)

    mlflow.genai.set_prompt_alias(RAG_ANSWER, "production", old_version)
    rolled_back = wait_for_version(RAG_ANSWER, old_version)
    sys_back = rag._kb_answer_messages(docs, [], Q)[0].content
    check("4c. @production 指回旧版本,秒级回到事实源字节",
          rolled_back is not None and sys_back == fill(RAG_ANSWER_SYSTEM, context=CTX, question=Q),
          f"回滚生效 {rolled_back:.2f}s(≤TTL=5s)" if rolled_back else "30s 内未回滚")
    client.delete_prompt_version(RAG_ANSWER, drill_version)
    try:
        gone = client.get_prompt_version(RAG_ANSWER, drill_version) is None
    except Exception:
        gone = True
    final = load_prompt(RAG_ANSWER)
    check("4d. 演练版本已删除,终态 @production 与 Git 事实源一致",
          gone and final.version == old_version and final.source != SOURCE_FALLBACK,
          f"final v{final.version}")

    # ---- 4e. AC3 白名单移出 = 分组级回滚(最轻的一级:连别名都不用动) ----
    fetches.clear()
    loader._fetch_from_registry = lambda name, alias: (fetches.append(name), real_fetch(name, alias))[1]
    try:
        settings.MLFLOW_PROMPTS_GROUPS = "global,fragments,router,chat"  # 去掉 rag
        loader.clear_prompt_cache()
        r_fb = load_prompt(RAG_ANSWER)
        routing_fb = rag._kb_routing_prompt(Q)
        router_after = load_prompt(ROUTER_REACT_DECISION)
        check("4e. 白名单移出 rag:四名字零网络回兜底,其余分组不受影响",
              r_fb.source == SOURCE_FALLBACK
              and routing_fb == expected_routing
              and router_after.source != SOURCE_FALLBACK
              and fetches == [ROUTER_REACT_DECISION],  # 只观测到非 rag 分组的解析
              f"窗口期解析请求: {fetches}")
    finally:
        settings.MLFLOW_PROMPTS_GROUPS = "global,fragments,router,chat,rag"
        loader._fetch_from_registry = real_fetch
        settings.MLFLOW_PROMPTS_CACHE_TTL_SECONDS = 60
        loader.clear_prompt_cache()

    mlflow.flush_trace_async_logging(terminate=True)
    print(f"\nUI: {settings.MLFLOW_TRACKING_URI}")
    if FAILURES:
        print(f"FAILED {len(FAILURES)}: {FAILURES}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
