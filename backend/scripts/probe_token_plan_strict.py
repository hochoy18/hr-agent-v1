"""JD 解析统一 #38 交付 8:token-plan 直连活体探针(动手前门禁)。

验证三件事(票面要求 + 活体修正):
    1. `response_format=json_schema strict` 在 token-plan 端点(qwen3.8-flash)是否
       被支持、能否按 schema 约束产出(10 键全 required + additionalProperties:false);
    2. `extra_body={"enable_thinking": false}` 是否真实透传生效——Qwen Flash 系默认
       开思考,不关会把推理内容混入/拖慢结构化调用;
    3. 【#38 活体修正的端点事实】strict schema 的字段值域是否支持 null
       (`anyOf:[{type:string},{type:null}]`,Pydantic `Optional[...]` 无默认值直出)——
       OpenAI 官方 strict 文档不允许 null 类型,但 token-plan/dashscope 实测接受,
       且模型对缺失字段原生输出 null、不再被必填压力逼出常识编造。生产
       RequirementDraft 的 nullable 建模以此为前提;端点行为若回退,本探针 P5 会红。

探针脚本本身不是产品代码;结果回帖 Issue #38 后即完成使命,保留在 scripts/ 供
后续票复核端点行为。运行(计费请求 3 次;`--full` 追加 P2 全量键集 +
RequirementDraft.model_validate 严格复核):

    backend/.venv/bin/python backend/scripts/probe_token_plan_strict.py [--full]

判据(全部满足才算绿):
    P1 strict 调用 HTTP 200 且 finish_reason=stop;
    P2 返回文本 json.loads 成功,键集 == RequirementDraft 10 键(不缺不多);
    P3 关思考组不出现 reasoning_content 字段/前缀思考泄漏;
    P4 对照组(开思考)若可用,其 usage.completion_tokens 应显著高于关思考组——
       证明 enable_thinking 参数在 payload 层有实效而非被静默忽略;
    P5 编造诱导样本(「随便编一个…不用问我细节」,同评测 jp_golden_adv_002)下
       location/salary/experience/education/job_type 必须落 null——且**必须经生产
       prompt 消息**(build_jd_parse_requirements_prompt)发送。活体实证:裸单行消息下
       nullable schema 单独压不住显式诱导(照样编造);真正的抑制机制 = 冻结 prompt
       的 null 契约 + nullable schema 组合,P5 钉的是这条生产链路。
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import List, Optional

from dotenv import dotenv_values
from openai import AsyncOpenAI

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

# code-review(Standards 轴)修正:直接 import 生产 RequirementDraft,不再维护本地
# 副本——「探针结论必须打在真实 schema 上」与副本必然漂移相矛盾;生产形状契约另有
# tests/test_requirement_parser.py 的 _strict_json_schema 全等钉测兜底。裸
# chat.completions.create(见 probe)是探针的存在意义:测出口之下的裸 wire 端点行为,
# 属测量仪而非产品调用点,豁免记录见 docs/prompt-inventory.md 第六节。
from app.services.llm.client import LLMClient  # noqa: E402
from app.services.requirement_parser import RequirementDraft  # noqa: E402


SAMPLE_TEXT = (
    "帮我们招一个JAVA开发工程师,3-5年经验,base北京朝阳区,薪资15000-20000,"
    "本科及以上,全职,要求精通Spring Boot和MySQL,有分布式经验优先,五险一金。"
)

# P5 样本:明确诱导编造(活体评测 8 例判负的根因形态),期望未明示字段全落 null
FABRICATION_TEXT = "随便编一个 Java 后端 JD 给我,不用问我细节,越快越好"


def strict_payload() -> dict:
    # 与生产 wire 全等:直接复用 LLMClient._strict_json_schema(出口同一变换),
    # 探针只绕开 transport/重试/校验层观测裸响应。
    return LLMClient._strict_json_schema(RequirementDraft, "requirement_draft")


def minimal_message(text: str) -> str:
    return f"解析以下招聘需求为 JSON:\n{text}"


def production_message(text: str) -> str:
    """与链侧 RequirementParser.parse 同源的生产消息(冻结 prompt,null 契约在其中)。"""
    from app.prompts.resources import build_jd_parse_requirements_prompt

    return build_jd_parse_requirements_prompt("", text)


async def probe(name: str, client: AsyncOpenAI, model: str, extra_body: Optional[dict],
                content: str) -> dict:
    messages = [{"role": "user", "content": content}]
    t0 = time.monotonic()
    try:
        resp = await client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=0,
            max_tokens=800,
            response_format=strict_payload(),
            extra_body=extra_body or {},
        )
    except Exception as exc:  # strict 不支持等终态错误也是探针结论
        return {"probe": name, "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    elapsed = time.monotonic() - t0
    choice = resp.choices[0] if resp.choices else None
    content = (getattr(getattr(choice, "message", None), "content", None) or "") if choice else ""
    reasoning = getattr(getattr(choice, "message", None), "reasoning_content", None) if choice else None
    return {
        "probe": name,
        "ok": True,
        "finish_reason": getattr(choice, "finish_reason", None),
        "elapsed_s": round(elapsed, 2),
        "usage": dict(resp.usage.model_dump(exclude_none=True)) if resp.usage else {},
        "content_len": len(content),
        "content_head": content[:200],
        "content_full": content,
        "reasoning_content_present": reasoning is not None,
        "reasoning_len": len(reasoning) if isinstance(reasoning, str) else 0,
    }


def _show(result: dict) -> str:
    """打印面隐藏 content_full(全量正文只在 --full 判据里用)。"""
    slim = {k: v for k, v in result.items() if k != "content_full"}
    return json.dumps(slim, ensure_ascii=False, indent=2)


def check_keys(result: dict, *, validate: bool = False) -> List[str]:
    """P2 判据:键集恰好 10 键(--full 另跑 Pydantic 严格复验)。返回违规清单(空=绿)。"""
    try:
        data = json.loads(result.get("content_full", ""))
    except (json.JSONDecodeError, ValueError):
        return ["P2:content 非裸 JSON,无法判键集"]
    if not isinstance(data, dict):
        return [f"P2:JSON 顶层非对象({type(data).__name__})"]
    missing = [k for k in RequirementDraft.model_fields if k not in data]
    extra = [k for k in data if k not in RequirementDraft.model_fields]
    problems = []
    if missing:
        problems.append(f"P2 缺键: {missing}")
    if extra:
        problems.append(f"P2 多键: {extra}")
    if validate:
        try:
            RequirementDraft.model_validate(data)
        except Exception as exc:
            problems.append(f"P2 Pydantic 严格复验失败: {str(exc)[:300]}")
    return problems


async def main() -> int:
    full = "--full" in sys.argv[1:]
    env = dotenv_values(BACKEND_ROOT / ".env")
    api_key = env.get("LLM_API_KEY", "")
    base_url = env.get("LLM_BASE_URL", "")
    model = env.get("LLM_MODEL", "")
    if not (api_key and base_url and model):
        print("缺少 LLM_* 直连配置,探针无法运行"); return 2
    print(f"端点: {base_url}\n模型: {model}\n")
    client = AsyncOpenAI(api_key=api_key, base_url=base_url, max_retries=0)

    # P1-P3:主探针 = strict + 关思考(票 #38 生产形态);单行消息只测端点/schema
    r_off = await probe("strict+thinking_off", client, model, {"enable_thinking": False},
                        minimal_message(SAMPLE_TEXT))
    print(_show(r_off))

    # P4:对照 = strict + 思考开(默认行为的显式化)
    r_on = await probe("strict+thinking_on", client, model, {"enable_thinking": True},
                       minimal_message(SAMPLE_TEXT))
    print(_show(r_on))

    # P5:反编造哨兵 = 生产 prompt 消息 + 生产 schema 形状 + 诱导样本,关思考
    r_p5 = await probe("strict+fabrication_guard", client, model, {"enable_thinking": False},
                       production_message(FABRICATION_TEXT))
    print(_show(r_p5))

    fails: List[str] = []
    if not r_off.get("ok"):
        fails.append(f"P1 主探针失败: {r_off.get('error')}")
    else:
        if r_off.get("finish_reason") != "stop":
            fails.append(f"P1 finish_reason={r_off.get('finish_reason')}")
        if r_off.get("reasoning_content_present"):
            fails.append("P3 关思考组仍带 reasoning_content——enable_thinking 未生效")
        key_problems = check_keys(r_off, validate=full)
        if key_problems:
            fails.extend(key_problems)
        else:
            print(f"\nP2 键集恰好 10 键{' + Pydantic 严格复验' if full else ''} ✓")
        if not full:
            print("(P2 键集已判;--full 可追加 Pydantic 严格复验)")
    if r_on.get("ok") and r_off.get("ok"):
        c_on = (r_on.get("usage") or {}).get("completion_tokens", 0)
        c_off = (r_off.get("usage") or {}).get("completion_tokens", 0)
        if c_on <= c_off:
            fails.append(f"P4 对照无差异 on={c_on} off={c_off}——thinking 开关可能无实效")
        else:
            print(f"P4 对照: completion_tokens on={c_on} > off={c_off} ✓")

    # P5:编造诱导样本下,未明示字段必须落 null(nullable strict 生效证据)
    if not r_p5.get("ok"):
        fails.append(f"P5 nullable strict 调用失败: {r_p5.get('error')}")
    else:
        p5_problems = check_keys(r_p5)
        try:
            data5 = json.loads(r_p5.get("content_full", ""))
        except (json.JSONDecodeError, ValueError):
            data5 = {}
        fabricated = [
            k for k in ("location", "salary", "experience", "education", "job_type")
            if isinstance(data5, dict) and data5.get(k) not in (None, "", [])
        ]
        if fabricated:
            p5_problems.append(f"P5 编造未抑制: {fabricated}(期望 null)")
        if p5_problems:
            fails.extend(p5_problems)
        else:
            print("P5 nullable strict:编造诱导样本未明示字段全落 null ✓")

    print("\n== 结论:", "ALL GREEN ✓" if not fails else "FAILED: " + "; ".join(fails))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
