#!/usr/bin/env python3
"""按 Langfuse 官方 best-practices 自审一条会话的 trace(Issue #18 回读自审件)。

用法: .venv/bin/python scripts/langfuse_trace_audit.py <session_id>
审计项:
  1) 一个请求一条 trace(trace 数,期望 agent.stream 单根;agent.router 平行
     trace 属结构性已知项,靠 session 视图聚合)
  2) 嵌套完整(孤儿 observation=0;根存在)
  3) 命名规范(动词/业务名;无 LangChain 默认名残留)
  4) input/output 齐(根 span 有始有终;GENERATION 带 usage)
  5) session/user/environment/tags/metadata(prompt.name/version/source)
  6) 敏感数据(手机/邮箱/身份证正则扫全量 io+metadata,期望 0)
退出码: 0 无红项;1 有孤儿/坏名字/缺 usage/PII 命中。
"""
import json
import os
import re
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(BACKEND_ROOT / "scripts"))
os.environ["LANGFUSE_ENABLED"] = "true"
os.environ["MLFLOW_DISABLE_AGENT_HINT"] = "1"

from app.core.observability import get_client, init_observability  # noqa: E402
from langfuse_readback import obj, tags_for, trace_names, wait_for_rows  # noqa: E402

assert init_observability()
c = get_client()
sid = sys.argv[1]
rows = wait_for_rows(c, session_id=sid, min_rows=3, timeout=60, settle=8)
assert rows, "session 无数据"
ids = {r["id"] for r in rows}
tn = trace_names(c, sid)
tg = tags_for(c, sid)

def tree():
    lines = []
    def walk(r, depth):
        pad = "  " * depth
        ud = r.get("usage_details") or {}
        cost = r.get("total_cost")
        lines.append(f"{pad}[{r.get('type')}] {r.get('name')} "
                     f"in={bool(r.get('input'))} out={bool(r.get('output'))} "
                     f"usage={ud or '-'} cost={cost if cost is not None else '-'}")
        for ch in rows:
            if ch.get("parent_observation_id") == r.get("id"):
                walk(ch, depth + 1)
    for r in rows:
        p = r.get("parent_observation_id")
        if not p or p not in ids:
            walk(r, 0)
    return lines

print(f"== session {sid} == traces={tn}\n")
print("\n".join(tree()))

red = []
orphans = [r for r in rows if r.get("parent_observation_id") and r["parent_observation_id"] not in ids]
gens = [r for r in rows if str(r.get("type")) == "GENERATION"]
bad_names = [r.get("name") for r in rows
             if r.get("name") in (None, "", "Chain", "RunnableSequence", "ChatOpenAI")
             and str(r.get("type")) != "GENERATION"]
print(f"\n1) trace 条数={len(set(tn))} names={tn}")
print(f"2) 孤儿={len(orphans)} 根={sum(1 for r in rows if not r.get('parent_observation_id'))}")
if orphans:
    red.append("孤儿 observation")
print(f"3) 坏名字={bad_names or '无'} (GENERATION 允许 ChatOpenAI 模型名)")
if bad_names:
    red.append("坏名字")
usage_ok = all(g.get("usage_details") for g in gens)
print(f"4) GENERATION={len(gens)} 全带usage={usage_ok}")
if gens and not usage_ok:
    red.append("GENERATION 缺 usage")
print(f"5) user={ {str(r.get('user_id'))[:8] for r in rows} } env={ {r.get('environment') for r in rows} }")
print(f"   tags={tg}")
prompt_keys = sorted({k for r in rows for k in obj(r.get("metadata")) if "prompt" in k.lower()})
print(f"   prompt 相关 metadata 键={prompt_keys or '(无)'}")
if not prompt_keys:
    red.append("prompt metadata 缺失")
PII = re.compile(r"1[3-9]\d{9}|\d{17}[\dXx]|[\w.+-]+@[\w-]+\.[\w.]+")
blob = json.dumps([{ "i": r.get("input"), "o": r.get("output"), "m": r.get("metadata")} for r in rows],
                  ensure_ascii=False)
pii_hits = len(PII.findall(blob))
print(f"6) PII 命中={pii_hits} 处")
if pii_hits:
    red.append(f"PII 命中 {pii_hits}")
for r in rows:
    if str(r.get("type")) == "GENERATION" and r.get("level") not in (None, "DEFAULT"):
        print(f"   ! {r.get('name')} level={r.get('level')} {r.get('status_message')}")

print("\n" + ("红项:" + str(red) if red else "自审无红项 ✓"))
sys.exit(1 if red else 0)
