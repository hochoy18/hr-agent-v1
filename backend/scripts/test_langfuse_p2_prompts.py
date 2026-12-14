#!/usr/bin/env python3
"""PR-2 registry 链真实环境验收(Issue #19 AC8):三态 trace 可见 → pin A/B → 体检绿。

    .venv/bin/python scripts/test_langfuse_p2_prompts.py

前置(**live session 专用,2026-12-11 当日按 ticket 约定延后执行**):
  1. 35 条 prompt 已一次性入库(scripts 无删除 API,库内不应有 catalog 外户头);
  2. UI 首轮 production 晋升已做(否则 5 号门 production 盘账会红,属预期报警);
  3. backend/.env 的 LANGFUSE_* 三键 + LANGFUSE_ENABLED=true。
只走 prompts API 与 observations 读回(**不碰 v2 metrics 配额**,100 次/周期那个);
对平台的全部写入 = run_sync 幂等复跑(内容一致时零写入)+ 无临时户头。

验证项(对齐 Issue #19 AC8,编号即输出前缀):
  1. 体检与幂等:run_check 全量 in_sync;对 global.system 连跑两次 run_sync,
     第二次全 skip、不产生新版本(AC4 幂等判据 live 复核);
  2. registry 态:清缓存后在 generation 观测内 load_prompt → source=registry,
     读回断言 ①该行 prompt_name/prompt_version == 解析结果(原生链接,#19 核心),
     ②trace 上任一行 metadata 带 prompt 三件套(双轨,#02 遗留在产);
  3. cache 态:同名字二次解析(新 trace)→ source=cache,同样有链接与三件套;
  4. 端到端:LLMService.generate_response(假传输,不发真实 LLM 请求)送进
     messages 的 system 与 registry 版本内容一致,业务调用正常返回;**原生链接
     必须在真实链形状上成立**(load_prompt 先于 traced_generation 解析,靠
     observability 接力轨在 generation 创建处消费 prompt= 参数成链——
     propagate 即时轨罩不住这种"先解析后 generation"的顺序);
  5. pin A/B:从 roster 找一个 ≥2 版本的户头,PROMPT=name@vA / @vB 两轮各自成链,
     平台侧读出两个不同 prompt_version(双版本证据);若无 ≥2 版本户头,降级为
     同版本 pin-vs-label 双通道 + 不存在的版本号→404→回退,并显性 SKIP;
  6. 失联回退:进程内把 platform.get_client 换成抛 ConnectionError 的替身(等价
     死端口;真拔网线同路径)→ 回退兜底常量 + WARNING + 业务照常完成,
     且该 trace 无 prompt 链接、metadata 三件套仍标 source=fallback(三态可见闭环)。
纪律:失联模拟放最后;finally 里还原 get_client、flush。Langfuse 无 MLflow
flush(terminate=True) 那种一次性坑,可放心多次 flush。
"""
from __future__ import annotations

import asyncio
import logging
import sys
import time
import uuid
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(BACKEND_ROOT / "scripts"))

from langfuse_readback import flatten_json  # noqa: E402  公共读回层(#18 沉淀)

FAILURES: list[str] = []
SKIPPED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def skip(name: str, detail: str = "") -> None:
    print(f"[SKIP] {name}" + (f" — {detail}" if detail else ""))
    SKIPPED.append(name)


def rows_with_prompt(client, session_id: str, timeout: int = 150) -> list[dict]:
    """按 session 轮询读回 observation 行,fields 加 **prompt 组**(原生链接证据)。

    不用 langfuse_readback.wait_for_rows:它的 fields 固定,不含 prompt 组。
    fields 刻意**不带 io/usage**(live 2026-12-11 门 4 教训:get_many 三轮
    ReadTimeout 把判定吞成 rows=0;链接/类型/三件套只需 core+metadata+prompt,
    最重的 e2e 全文 io 是不必要的超时放大器)。
    """
    deadline = time.time() + timeout
    rows: list[dict] = []
    while time.time() < deadline:
        try:
            res = client.api.observations.get_many(
                session_id=session_id,
                fields="core,basic,metadata,prompt",
                limit=100,
            )
            rows = [
                r.model_dump() if hasattr(r, "model_dump") else dict(vars(r))
                for r in (res.data or [])
            ]
        except Exception as exc:
            print(f"    get_many 异常(重试): {type(exc).__name__}: {str(exc)[:120]}")
            rows = []
        if any(r.get("prompt_name") for r in rows) or len(rows) >= 2:
            return rows
        time.sleep(3)
    if not rows:
        # 可判定性:空行集=读回通道故障/ingestion 延迟,不等于"链接不存在"——
        # FAIL 时先按网络问题复跑,别急着怀疑接力轨本体(2/3/7 同函数绿着)。
        print(f"    [warn] {session_id}: 窗口({timeout}s)内未读回任何行——"
              "读回失败≠无链接,先复跑再定性")
    return rows


def linked_row(rows: list[dict], name: str, version: int) -> dict | None:
    """任一行原生链接命中 (name, version) 即返回该行。"""
    return next(
        (r for r in rows
         if r.get("prompt_name") == name and int(r.get("prompt_version") or -1) == version),
        None,
    )


def has_triple(rows: list[dict], name: str, source: str) -> bool:
    """metadata 双轨:任一行拍平后的 metadata 串同时含名字与该来源标记。"""
    blob = " ".join(flatten_json(r.get("metadata")) for r in rows)
    return name in blob and f'"{source}"' in blob


def main() -> int:
    from app.core.config import settings
    from app.core import observability

    if not observability.init_observability():
        print("[ABORT] LANGFUSE_ENABLED/三键未就绪:先配 .env(不在聊天里贴 key 值)")
        return 2
    client = observability.get_client()

    from app.prompts import loader, platform
    from app.prompts.catalog import GLOBAL_SYSTEM, GLOBAL_SYSTEM_TEXT
    from app.prompts.loader import SOURCE_CACHE, SOURCE_REGISTRY, load_prompt
    from app.prompts.sync import (
        DEFAULT_PROMOTION_LABEL,
        SOURCE_MARKER_LABEL,
        STATUS_IN_SYNC,
        registry_roster,
        run_check,
        run_sync,
    )

    settings.LANGFUSE_PROMPTS_ENABLED = True
    settings.LANGFUSE_PROMPTS_GROUPS = "global,fragments,router,chat"
    loader.clear_prompt_cache()

    # ---- 0. 前置:库里有货才谈验收 ----
    try:
        probe = platform.get_prompt_raw(client, GLOBAL_SYSTEM, label="latest")
    except Exception as exc:
        print(f"[ABORT] registry 未就绪({type(exc).__name__}: {str(exc)[:140]})"
              "\n  先跑:python scripts/sync_prompts.py && python scripts/sync_prompts.py --promote"
              "\n  (35 条一次性入库+首轮晋升,见 Issue #19 延后项)")
        return 2
    print(f"[ok] 前置:global.system latest=v{probe.version}")

    # ---- 1. 体检与幂等 ----
    findings = run_check()
    offenders = [f for f in findings if f.status != STATUS_IN_SYNC]
    check("1a. --check 全量 in_sync", not offenders,
          f"{len(findings)} 项" + ("" if not offenders else f";异常 {[f.name for f in offenders][:6]}"))
    run_sync(names=[GLOBAL_SYSTEM])
    second = run_sync(names=[GLOBAL_SYSTEM])
    meta = registry_roster(client).get(GLOBAL_SYSTEM)
    check("1b. sync 幂等(复跑零新版本)",
          all(a.action == "skip" for a in second),
          f"actions={[a.action for a in second]} versions={len(meta.versions) if meta else '?'}")

    # ---- 2. registry 态:generation 内解析 → 原生链接 + 三件套 ----
    sid_reg = f"p2-reg-{uuid.uuid4().hex[:10]}"
    loader.clear_prompt_cache()
    with client.start_as_current_observation(name="llm.p2-registry", as_type="generation") as gen:
        observability.set_trace_context(session_id=sid_reg, tags={"script": "langfuse-p2"})
        r1 = load_prompt(GLOBAL_SYSTEM)
    client.flush()
    rows1 = rows_with_prompt(client, sid_reg)
    check("2a. 解析走 registry", r1.source == SOURCE_REGISTRY,
          f"source={r1.source} v={r1.version}")
    hit = linked_row(rows1, GLOBAL_SYSTEM, int(r1.version))
    check("2b. trace 原生链接 prompt_name/version(#19 核心)",
          hit is not None,
          f"rows={len(rows1)} link={(hit or {}).get('prompt_name')}/v{(hit or {}).get('prompt_version')}")
    if hit is None:
        # 平台只对 generation 建链接:若读不到,把全部行的链接字段打出来供定位
        print("    ", [(r.get("type"), r.get("prompt_name"), r.get("prompt_version")) for r in rows1])
    check("2c. metadata 三件套双轨仍在", has_triple(rows1, GLOBAL_SYSTEM, "registry"),
          f"rows={len(rows1)}")

    # ---- 3. cache 态:新 trace 二次解析 ----
    sid_cache = f"p2-cache-{uuid.uuid4().hex[:10]}"
    with client.start_as_current_observation(name="llm.p2-cache", as_type="generation"):
        observability.set_trace_context(session_id=sid_cache, tags={"script": "langfuse-p2"})
        r2 = load_prompt(GLOBAL_SYSTEM)
    client.flush()
    rows2 = rows_with_prompt(client, sid_cache)
    check("3a. 二次解析命中 TTL 缓存", r2.source == SOURCE_CACHE, f"source={r2.source}")
    check("3b. cache 态同样有原生链接",
          linked_row(rows2, GLOBAL_SYSTEM, int(r2.version)) is not None, f"rows={len(rows2)}")
    check("3c. cache 态三件套 source=cache", has_triple(rows2, GLOBAL_SYSTEM, "cache"), "")

    # ---- 4. LLMService 端到端(假传输:只验 messages 组装,不发真实请求) ----
    from app.services.llm_service import LLMService

    captured: list = []

    class _Msg:
        content = "ok"

    class _Resp:
        choices = [type("C", (), {"message": _Msg()})]

    class _Completions:
        async def create(self, **kwargs):
            captured.append(kwargs)
            return _Resp()

    svc = LLMService()
    svc.client.chat = type("Chat", (), {"completions": _Completions()})()
    sid_e2e = f"p2-e2e-{uuid.uuid4().hex[:10]}"
    # 外层用 span(as_type="span"):复刻真实链形状——generation 是 llm_service 里
    # traced_generation 自己开的,门 4b 要验的就是接力轨跨这层"先解析后 generation"成链。
    # (SDK 5.x 无 start_as_current_span,便捷法已收敛为 start_as_current_observation)
    # 门 4b 恒红根因(#21 live 复跑 2026-12-12 定位):set_trace_context 通道 3 是
    # "enter 不 detach"的 propagate,函数返回时局部 pc 随引用清零被 GC,生成器
    # finally 当场 detach——外层 span 行仍能盖到 session(enter 期直写),但后续
    # traced_generation 子行拿不到 session 行属性,session 读回永不可见。真实链的
    # session 由入口活体罩承载(tracing_config 回调 envelope / traced_span 的
    # session_id 长活罩),故此处补一层等价活体罩复刻该形状;通道 3 门面语义
    # 修正(承诺继承 vs 即进即出)列入 #21 收尾报告的后续项,不在本票动门面。
    from langfuse import propagate_attributes

    with client.start_as_current_observation(name="p2-e2e", as_type="span"), \
            propagate_attributes(session_id=sid_e2e):
        observability.set_trace_context(session_id=sid_e2e, tags={"script": "langfuse-p2"})
        reply = asyncio.run(svc.generate_response("你好"))
    client.flush()
    sent = captured[0]["messages"][0] if captured else {}
    check("4a. 业务链路绿:system==registry 内容且正常返回",
          reply == "ok" and sent == {"role": "system", "content": GLOBAL_SYSTEM_TEXT},
          f"reply={reply!r} sys_len={len(str(sent.get('content', '')))}")
    # 接力轨证据:真实链形状(解析在 traced_generation 之外)也要在 generation 行上出链接
    rows4 = rows_with_prompt(client, sid_e2e)
    hit4 = linked_row(rows4, GLOBAL_SYSTEM, int(r1.version))
    # type 断言大小写无关:observations REST 回的是大写枚举(#21 live 实测
    # 'GENERATION';旧判据写死小写,门 4b 自入库起第二子句从未成立过)。
    check("4b. 接力轨原生链接:真实链形状成链于 generation observation",
          hit4 is not None and str(hit4.get("type") or "").upper() == "GENERATION",
          f"rows={len(rows4)} hit={(hit4 or {}).get('type')}"
          f" types={[(r.get('type'), r.get('prompt_name')) for r in rows4][:8]}")

    # ---- 5. pin A/B(PROMPT=name@version 注入,AC3 语法不变的 live 证据) ----
    os_env = __import__("os").environ
    two_ver = None
    for nm, m in sorted(registry_roster(client).items()):
        if len(getattr(m, "versions", []) or []) >= 2 and nm in loader.PROMPTS:
            two_ver = (nm, sorted(m.versions)[0], sorted(m.versions)[-1])
            break
    try:
        if two_ver:
            v_lo, v_hi = two_ver[1], two_ver[2]
            evid = {}
            for tag, v in (("A", v_lo), ("B", v_hi)):
                sid = f"p2-pin{tag}-{uuid.uuid4().hex[:8]}"
                loader.clear_prompt_cache()
                os_env["PROMPT"] = f"{two_ver[0]}@{v}"
                with client.start_as_current_observation(name=f"llm.p2-pin{tag}", as_type="generation"):
                    observability.set_trace_context(session_id=sid, tags={"script": "langfuse-p2"})
                    rp = load_prompt(two_ver[0])
                client.flush()
                rows = rows_with_prompt(client, sid)
                evid[tag] = (rp.source, rp.version, rp.pinned,
                             linked_row(rows, two_ver[0], v) is not None)
            check("5a. 双版本 A/B:各自钉中且平台可分",
                  all(e[0] == SOURCE_REGISTRY and e[2] and e[3] for e in evid.values())
                  and evid["A"][1] == v_lo and evid["B"][1] == v_hi,
                  f"{two_ver[0]}: A={evid['A']} B={evid['B']}")
        else:
            skip("5a. 双版本 A/B", "registry 尚无 ≥2 版本的户头(UI 改文案→sync→复跑本脚本即满足)")
        # 同版本双通道 + 幽灵版本(全场景都跑)
        loader.clear_prompt_cache()
        os_env["PROMPT"] = f"{GLOBAL_SYSTEM}@{int(r1.version)}"
        pinned_same = load_prompt(GLOBAL_SYSTEM)
        loader.clear_prompt_cache()
        os_env["PROMPT"] = f"{GLOBAL_SYSTEM}@99999999"
        ghost = load_prompt(GLOBAL_SYSTEM)
        check("5b. pin 通道:同版本钉中 pinned=True;幽灵版本 404→回退",
              pinned_same.source == SOURCE_REGISTRY and pinned_same.pinned
              and pinned_same.version == int(r1.version)
              and ghost.source == "fallback",
              f"pin=v{pinned_same.version}/pinned={pinned_same.pinned}; ghost={ghost.source}")
    finally:
        os_env.pop("PROMPT", None)
        loader.clear_prompt_cache()

    # ---- 6. label 在场性(晋升纪律的 live 快照,为 t10 门复核) ----
    labels = sorted(set(getattr(meta, "labels", []) or []))
    check("6. roster labels 含晋升标+源标",
          DEFAULT_PROMOTION_LABEL in labels and SOURCE_MARKER_LABEL in labels,
          f"labels={labels}")

    # ---- 7. 失联回退(放最后;进程内替换 client,等价死端口,不动平台) ----
    warnings: list[str] = []

    class _Grab(logging.Handler):
        def emit(self, record):
            warnings.append(record.getMessage())

    handler = _Grab(level=logging.WARNING)
    logging.getLogger("app.prompts.loader").addHandler(handler)
    real_get_client = platform.get_client
    sid_off = f"p2-offline-{uuid.uuid4().hex[:10]}"

    class _Dead:
        def get_prompt(self, *a, **k):
            raise ConnectionError("langfuse unreachable (模拟失联)")

    try:
        platform.get_client = lambda: _Dead()
        loader.clear_prompt_cache()
        with client.start_as_current_observation(name="llm.p2-offline", as_type="generation"):
            observability.set_trace_context(session_id=sid_off, tags={"script": "langfuse-p2"})
            r3 = load_prompt(GLOBAL_SYSTEM)
        client.flush()
        rows3 = rows_with_prompt(client, sid_off, timeout=30)
        check("7a. 失联回退兜底不抛错", r3.source == "fallback" and r3.template,
              f"source={r3.source}")
        check("7b. 回退打了 WARNING",
              any("回退" in w and GLOBAL_SYSTEM in w for w in warnings),
              warnings[0][:110] if warnings else "(无 WARNING 日志)")
        check("7c. 失联态无原生链接、三件套标 fallback(三态可见闭环)",
              not any(r.get("prompt_name") for r in rows3)
              and has_triple(rows3, GLOBAL_SYSTEM, "fallback"),
              f"links={[(r.get('prompt_name'), r.get('prompt_version')) for r in rows3 if r.get('prompt_name')]}")
    finally:
        platform.get_client = real_get_client
        logging.getLogger("app.prompts.loader").removeHandler(handler)
        loader.clear_prompt_cache()
        client.flush()

    ui = settings.LANGFUSE_BASE_URL
    print(f"\nUI: {ui}(prompt global.system 的版本页可见链接)")
    if SKIPPED:
        print(f"SKIP {len(SKIPPED)}: {SKIPPED}")
    if FAILURES:
        print(f"FAILED {len(FAILURES)}: {FAILURES}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
