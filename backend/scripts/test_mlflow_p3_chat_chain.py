#!/usr/bin/env python3
# ⚠️ 已失活(Issue #19 / PR-2,2026-12-11):settings.MLFLOW_PROMPTS_* 与
# linkedPrompts 内部 API 已删,本脚本现跑必炸;断言的 registry 面证据已换轨
# 至 scripts/test_langfuse_p2_prompts.py。全量改写 test_langfuse_p0–p10 归
# PR-3(docs/plan-langfuse-migration.md §3),届时删除本文件。
"""T3 对话主链真实环境自测 + @production 回滚演练(Issue #4)。

    .venv/bin/python scripts/test_mlflow_p3_chat_chain.py

前置:本地 MLflow server 已启动(见 docs/runbook-mlflow.md;本脚本自己会跑
sync + 晋升,无需预跑 sync_prompts.py)。

验证项(对齐 Issue #4 验收标准):
  0. sync(幂等)→ 四个名字 @production 晋升(router/chat/fragments 首次上线);
     脚本内晋升/回滚 = runbook §四 人工纪律的演练等价物,仅限自测环境;正常晋升
     仍须评估通过后人工执行;
  1. AC1 白名单含 router/chat/fragments 时,主链三段(路由→闲聊→记忆)在
     **开启态**渲染与迁移前逐字节一致(registry 内容=事实源,双保险);
  2. AC2 记忆片段被宿主正确组合;registry 里宿主模板=占位符(UI 预览形状),
     渲染成品=完整(无 {{}} 残留);
  3. AC1 trace 根 span 的 linkedPrompts 可见 router/chat/fragments 版本号;
  4. AC3 回滚演练:router 注册临时标记版本→晋升→解析到新文案→@production
     指回旧版→回到旧文案(不发版、不重启、不重编译)。演练把 TTL 缩到 5s 观察
     **自然到期**传播(生产默认 60s=最迟 60s,新进程/清缓存立即);只演 router——
     chat/fragments 与其同走 loader 别名解析,语义一致。演练版本删除,
     终态 @production 与 Git 事实源一致。
顺序纪律(p2 同款):读回 trace 在演练改 registry **之前**;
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

MEM = "用户: 帮我生成JD\n助手: 好的，已完成"
MSG = "写一封面试邀约邮件"
ATTACHMENTS = [{"name": "resume.pdf", "extension": "pdf"}]
INTENTS = ["chat", "jd_generate", "resource_delete"]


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


def svc_stub():
    from types import SimpleNamespace

    return SimpleNamespace(
        tool_registry={
            "jd_generate": SimpleNamespace(
                name="generate_jd", description="按需求生成岗位JD与评分标准", prerequisites=["需求描述"]
            ),
            "resource_delete": SimpleNamespace(
                name="delete_resource", description="删除已生成资源", prerequisites=["目标资源"]
            ),
        },
        _graph_artifacts=[1, 2],
    )


def main() -> int:
    from app.core.config import settings
    from app.prompts import loader
    from app.prompts.catalog import (
        CHAT_ANSWER_WITH_MEMORY,
        FRAGMENTS_MEMORY_HEADER,
        GLOBAL_SYSTEM,
        ROUTER_REACT_DECISION,
    )
    from app.prompts.loader import SOURCE_FALLBACK, load_prompt

    # 白名单:对话主链四分组(等价 .env 灰度,不改配置文件)
    settings.MLFLOW_PROMPTS_ENABLED = True
    settings.MLFLOW_PROMPTS_GROUPS = "global,router,chat,fragments"
    settings.MLFLOW_PROMPTS_ALIAS = "production"
    loader.clear_prompt_cache()

    import mlflow
    import mlflow.genai
    from mlflow.tracking import MlflowClient

    mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
    mlflow.set_experiment(f"{settings.MLFLOW_EXPERIMENT_NAME}-p3-chat")
    loader._tracking_uri_set = True  # 脚本已设 URI+实验,防 loader 首取数切走活跃实验
    client = MlflowClient()

    # ---- 0. sync + 晋升(人工动作的脚本化,判据:幂等 + 名字齐) ----
    from app.prompts.sync import run_sync

    names = [GLOBAL_SYSTEM, FRAGMENTS_MEMORY_HEADER, ROUTER_REACT_DECISION, CHAT_ANSWER_WITH_MEMORY]
    actions = run_sync(names=names)
    registered = [a.name for a in actions if a.action == "register"]
    for a in actions:
        print(f"  sync: [{a.action}] {a.name} v{a.version} {a.reason}")
    rerun = run_sync(names=names, dry_run=True)  # 幂等判据:同步后立即重跑,计划应全 skip
    check("0a. sync 幂等(同步后 dry-run 重跑 = 全 skip,零新版本)",
          all(a.action == "skip" for a in rerun),
          f"首跑新注册: {registered or '无'};重跑计划: " + ", ".join(f"{a.name}:{a.action}" for a in rerun))
    promoted = {}
    for n in names:
        pv = mlflow.genai.load_prompt(n)
        mlflow.genai.set_prompt_alias(n, "production", int(pv.version))
        promoted[n] = int(pv.version)
    print("  @production:", promoted)

    # ---- 1. AC1 开启态主链三段 = 迁移前字节 ----
    from app.agent import routing_agent as ra
    from app.agent.chains.core import _AgentServiceCoreMixin
    from app.prompts.catalog import (
        CHAT_ANSWER_WITH_MEMORY_TEXT,
        ROUTER_REACT_DECISION_SYSTEM,
        ROUTER_REACT_DECISION_USER,
    )
    from app.prompts.fragments import MEMORY_HEADER, build_memory_section

    with mlflow.start_span(name="p3-chat-chain"):
        router_system, router_human = ra._react_roundtrip(svc_stub(), INTENTS, MSG, ATTACHMENTS)
        core = object.__new__(_AgentServiceCoreMixin)
        chat_prompt = core._build_memory_augmented_prompt(MSG, MEM)
        router_resolved = load_prompt(ROUTER_REACT_DECISION)
        chat_resolved = load_prompt(CHAT_ANSWER_WITH_MEMORY)
        frag_resolved = load_prompt(FRAGMENTS_MEMORY_HEADER)
    rid = mlflow.get_last_active_trace_id() or ""

    def fill(template: str, **kw) -> str:
        for k, v in kw.items():
            template = template.replace("{{%s}}" % k, str(v))
        return template

    expected_system = fill(
        ROUTER_REACT_DECISION_SYSTEM,
        tools=ra._tool_text(svc_stub(), INTENTS),
        intents=", ".join(INTENTS),
    )
    expected_human = fill(
        ROUTER_REACT_DECISION_USER,
        message=MSG,
        attachments=ra._attachment_text(ATTACHMENTS),
        artifact_count=2,
    )
    expected_chat = fill(
        CHAT_ANSWER_WITH_MEMORY_TEXT,
        memory_section=build_memory_section(MEM),
        message=MSG,
    )
    # 注意:_react_roundtrip/_build_memory_augmented_prompt 已在 span 内先取数,
    # 这里再 load 一次多为 cache 命中(source=registry|cache,绝不能是 fallback)。
    check("1a. router 开启态解析自 registry(或 TTL 缓存)且渲染与事实源逐字节一致",
          router_resolved.source != SOURCE_FALLBACK
          and router_resolved.version == promoted[ROUTER_REACT_DECISION]
          and router_system == expected_system and router_human == expected_human,
          f"source={router_resolved.source} v{router_resolved.version}")
    check("1b. chat 宿主开启态解析自 registry 且组合片段头正确",
          chat_resolved.source != SOURCE_FALLBACK and frag_resolved.source != SOURCE_FALLBACK
          and chat_resolved.version == promoted[CHAT_ANSWER_WITH_MEMORY]
          and frag_resolved.version == promoted[FRAGMENTS_MEMORY_HEADER]
          and chat_prompt == expected_chat,
          f"chat v{chat_resolved.version} frag v{frag_resolved.version}")
    check("1c. 记忆为空短路不受白名单影响",
          core._build_memory_augmented_prompt(MSG, "") == MSG)

    # ---- 2. AC2 预览=占位符,成品=完整 ----
    for n, rendered in ((ROUTER_REACT_DECISION, router_system + router_human),
                        (CHAT_ANSWER_WITH_MEMORY, chat_prompt)):
        slots = "{{tools}}" if n == ROUTER_REACT_DECISION else "{{memory_section}}"
        registry_template = mlflow.genai.load_prompt(f"prompts:/{n}@production").template
        check(f"2a. {n}: registry 模板含 {slots}(UI 预览=占位符),渲染成品无残留占位",
              slots in str(registry_template) and "{{" not in rendered,
              f"预览形状={type(registry_template).__name__}")
    check("2b. 片段头经宿主组合后进成品(头句+记忆原文顺序完整)",
          f"{MEMORY_HEADER}\n{MEM}" in chat_prompt)

    # ---- 读回 trace(必须在演练改 registry 之前) ----
    print("\n>> flush 并读回 trace")
    mlflow.flush_trace_async_logging()
    trace = fetch_trace(mlflow, rid)
    linked = str(trace.data.spans[0].attributes.get("mlflow.linkedPrompts", "")) if trace else ""
    check("3. trace 可见 router/chat/fragments 版本(link_to_model)",
          all(n in linked for n in (ROUTER_REACT_DECISION, CHAT_ANSWER_WITH_MEMORY, FRAGMENTS_MEMORY_HEADER))
          and str(router_resolved.version) in linked,
          linked[:150])

    # ---- 4. AC3 @production 回滚演练(router,每请求解析路径) ----
    # 临时版本=同槽位集、system 首行加标记(仅文案变,守卫不拦——合法晋升的形状)
    drill_system = ROUTER_REACT_DECISION_SYSTEM.replace(
        "你是 HR Agent 的 ReAct 路由器。", "你是 HR Agent 的 ReAct 路由器。【回滚演练标记】"
    )
    drill_pv = mlflow.genai.register_prompt(
        name=ROUTER_REACT_DECISION,
        template=[{"role": "system", "content": drill_system},
                  {"role": "user", "content": ROUTER_REACT_DECISION_USER}],
        commit_message="T3 回滚演练临时版本(演练后删除)",
        tags={"note": "rollback-drill", "git_sha": "DRILL-NOT-FROM-GIT"},
    )
    drill_version = int(drill_pv.version)
    old_version = promoted[ROUTER_REACT_DECISION]
    # 演练把 TTL 缩到 5s:自然到期路径的生效延迟 ≈ TTL,量级判据"秒级"不变
    # (生产默认 60s = 最迟 60s,新进程/清缓存立即生效)
    settings.MLFLOW_PROMPTS_CACHE_TTL_SECONDS = 5

    def wait_for_version(target: int) -> "float | None":
        """不清缓存,靠 TTL 自然到期观察别名移动的生效延迟(模拟线上请求流)。"""
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < 30:
            r = load_prompt(ROUTER_REACT_DECISION)
            if r.version == target:
                return time.perf_counter() - t0
            time.sleep(0.2)
        return None

    loader.clear_prompt_cache()  # 起点:丢弃 60s-TTL 时代的旧条目(到期时刻按写入时 TTL 定)
    load_prompt(ROUTER_REACT_DECISION)  # 回温:旧版本按 5s-TTL 入缓存,模拟在跑的请求流(不清缓存等自然到期)
    mlflow.genai.set_prompt_alias(ROUTER_REACT_DECISION, "production", drill_version)
    seen_new = wait_for_version(drill_version)
    sys_new, _ = ra._react_roundtrip(svc_stub(), INTENTS, MSG, ATTACHMENTS)
    check("4a. 晋升新版本后解析到新文案(不发版、不重启、不重编译)",
          seen_new is not None and "【回滚演练标记】" in sys_new,
          f"v{old_version}→v{drill_version} 生效 {seen_new:.1f}s" if seen_new else "30s 内未生效")

    mlflow.genai.set_prompt_alias(ROUTER_REACT_DECISION, "production", old_version)
    rolled_back = wait_for_version(old_version)
    sys_back, human_back = ra._react_roundtrip(svc_stub(), INTENTS, MSG, ATTACHMENTS)
    check("4b. @production 指回旧版本,秒级生效",
          rolled_back is not None and sys_back == expected_system and human_back == expected_human,
          f"回滚生效 {rolled_back:.2f}s(≤TTL=5s,秒级)" if rolled_back else "30s 内未回滚")

    # 清理演练版本,终态核对
    client.delete_prompt_version(ROUTER_REACT_DECISION, drill_version)
    try:
        gone = client.get_prompt_version(ROUTER_REACT_DECISION, drill_version) is None
    except Exception:
        gone = True  # RESOURCE_DOES_NOT_EXIST 同样视为已删除
    final = load_prompt(ROUTER_REACT_DECISION)
    check("4c. 演练版本已删除,终态 @production 与 Git 事实源一致",
          gone and final.version == old_version and sys_back == expected_system,
          f"final v{final.version}")
    settings.MLFLOW_PROMPTS_CACHE_TTL_SECONDS = 60

    mlflow.flush_trace_async_logging(terminate=True)
    print(f"\nUI: {settings.MLFLOW_TRACKING_URI}")
    if FAILURES:
        print(f"FAILED {len(FAILURES)}: {FAILURES}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
