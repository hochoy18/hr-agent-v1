#!/usr/bin/env python3
"""Issue #18 AC:chat / jd 链 live 出 trace(rag 链由 test_langfuse_p1.py 覆盖)。

跑真实 AgentGraphService.run_stream 两条链(闲聊 + JD 生成),回读 Langfuse
平台断言:trace 出数、user/environment 全行落值、trace_name=agent.stream、
route.* 标签、GENERATION 带 usage。需要开发库 + LLM 网关 + LANGFUSE 密钥,
故不并入 pytest,手动/CI 门禁单独跑;逐条 best-practices 自审见
scripts/langfuse_trace_audit.py <session_id>。

用法: .venv/bin/python scripts/test_langfuse_live_chains.py
退出码: 0 全绿;1 有 FAIL(打印失败清单)。
"""
from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(BACKEND_ROOT / "scripts"))

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
os.environ.setdefault("LANGFUSE_ENABLED", "true")

FAILURES = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def main() -> int:
    from langfuse_readback import tags_for, trace_names, wait_for_rows

    from app.core.observability import get_client, init_observability, is_enabled

    check("init", init_observability() and is_enabled())
    client = get_client()

    from app.core.database import AsyncSessionLocal

    async def all_scenarios():
        from sqlalchemy import text

        from app.agent.bridge import AgentGraphService
        from app.agent.checkpoint import init_checkpointer, get_checkpointer
        from app.services.agent_service import AgentService

        async with AsyncSessionLocal() as db:
            r = await db.execute(text("SELECT id FROM users LIMIT 1"))
            row = r.first()
            user_id = str(row[0]) if row else None
        check("找到测试用户", bool(user_id), user_id or "(users 表为空)")
        if not user_id:
            return None

        await init_checkpointer()
        from uuid import UUID as U

        results = {}
        for tag, message in (
            ("chat", "你好,你能帮我做什么?"),
            ("jd", "帮我生成一份高级Python工程师JD:上海,3年以上经验,熟悉FastAPI和PostgreSQL"),
        ):
            conv = str(uuid.uuid4())
            evs: list = []
            try:
                async with AsyncSessionLocal() as db:
                    svc = AgentService(db)
                    gs = AgentGraphService(checkpointer=get_checkpointer())
                    async for ev in gs.run_stream(
                        agent_service=svc, user_id=U(user_id), conversation_id=conv,
                        message=message, auto_execute=True,
                    ):
                        evs.append(ev if isinstance(ev, dict) else {"type": str(ev)})
                results[tag] = (conv, evs)
                check(f"{tag} 跑通", any(e.get("type") in ("final", "interrupt") for e in evs),
                      f"types={[e.get('type') for e in evs][:12]}")
            except Exception as exc:
                results[tag] = (conv, evs)
                check(f"{tag} 跑通", False, f"{type(exc).__name__}: {str(exc)[:220]}")
        return (user_id, results)

    outcome = asyncio.run(all_scenarios())
    if not outcome:
        return 1
    user_id, results = outcome

    client.flush()
    for tag, (conv, evs) in results.items():
        rows = wait_for_rows(client, session_id=conv, min_rows=2)
        print(f"\n  == {tag} == conv={conv} rows={len(rows)}")
        for r in rows:
            print(f"    - [{r.get('type')}] {r.get('name')} user={str(r.get('user_id'))[:8]} "
                  f"env={r.get('environment')} usage={r.get('usage_details')}")
        types = {str(r.get("type")) for r in rows}
        check(f"{tag} trace 出数据", bool(rows), f"{len(rows)} rows")
        check(f"{tag} user/environment 全行", bool(rows) and all(
            r.get("user_id") == user_id and r.get("environment") for r in rows))
        try:
            tn = [n for n in trace_names(client, conv) if n]
            tg = tags_for(client, conv)
        except Exception as exc:
            tn, tg = [], [f"(metrics 异常 {exc})"]
        check(f"{tag} trace_name=agent.stream", "agent.stream" in tn, f"names={tn}")
        check(f"{tag} route 标签", any(t.startswith("route.intent") for t in tg), f"tags={tg}")
        check(f"{tag} GENERATION 存在", "GENERATION" in types, f"types={sorted(types)}")

    print("\n" + "=" * 50)
    chat_conv = results.get("chat", ("?", []))[0]
    jd_conv = results.get("jd", ("?", []))[0]
    print("失败:" + str(FAILURES) if FAILURES else f"chat/jd 链 live 全绿 ✓ chat={chat_conv} jd={jd_conv}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
