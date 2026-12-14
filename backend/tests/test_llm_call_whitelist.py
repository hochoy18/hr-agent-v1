"""chat 出口收缩性白名单钉测(Issue #37,ADR-0006):file:line 级对账,只许减不许增。

AST 扫描 app/ 下七类引用(注释与 docstring 不算,`observability.py` 用法示例
因此不触发):

    openai_import    import openai / from openai import …
    openai_ctor      OpenAI(…) / AsyncOpenAI(…) 裸 SDK 构造
    chat_create      ….chat.completions.create(…) 调用
    lc_import        from langchain_openai… / from langchain.agents…(chat 封装机械)
    chatopenai_ctor  ChatOpenAI(…) 构造
    lc_consumer      create_agent(…) / get_chat_model(…) / get_router_model(…) /
                     ToolStrategy(…) 消费点
    dify_call        ….call_workflow_sync(…) / call_workflow_stream(…)

判定(收缩治理的三种红):
    1. egress 名单只许 `app/services/llm/client.py`,且它必须真实持有全仓唯一
       `chat.completions.create` 调用点——出口不腐;
    2. egress 之外的命中与 `tests/llm_call_whitelist.json`(groups+exemptions)
       的 (file,line,kind) 全等——**新增即红**(新裸调用没走 LLMClient);
    3. 名单条目与实际命中全等——**变少也红**(迁走/删掉的点必须同票缩名单,
       "只许减"要落在清单同步上,不然存量面被藏起来);行号漂移同红
       (条目 code 必须出现在记录行上,file:line 级对账)。
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Iterator, Set, Tuple

_HERE = Path(__file__).resolve().parent
BACKEND = _HERE.parent
APP = BACKEND / "app"
WHITELIST_PATH = _HERE / "llm_call_whitelist.json"

EGRESS = "app/services/llm/client.py"

KINDS = {
    "openai_import",
    "openai_ctor",
    "chat_create",
    "lc_import",
    "chatopenai_ctor",
    "lc_consumer",
    "dify_call",
}

# 每组允许的引用类型(条目放错组=声明与语义不符,红)
GROUP_KINDS = {
    "chat_raw": {"openai_import", "openai_ctor", "chat_create"},
    "langchain_chat": {"lc_import", "chatopenai_ctor", "lc_consumer"},
    "dify": {"dify_call"},
}

# 消费点/构造点的函数名面(按 Name/Attribute 末名匹配)
_CHAT_MODEL_FUNCS = {"create_agent", "get_chat_model", "get_router_model", "ToolStrategy"}
_SDK_CTOR_FUNCS = {"OpenAI", "AsyncOpenAI"}
_DIFY_FUNCS = {"call_workflow_sync", "call_workflow_stream"}

Hit = Tuple[str, int, str]  # (repo-relative posix path, lineno, kind)


def _rel(path: Path) -> str:
    return path.relative_to(BACKEND).as_posix()


def _app_sources() -> Iterator[Path]:
    return (
        p
        for p in sorted(APP.rglob("*.py"))
        if "__pycache__" not in p.parts
    )


def _func_name(node: ast.Call) -> str:
    f = node.func
    if isinstance(f, ast.Attribute):
        return f.attr
    if isinstance(f, ast.Name):
        return f.id
    return ""


def _is_chat_create(node: ast.Call) -> bool:
    """…chat.completions.create(…)——链尾三节匹配即可,不限 receiver。"""
    f = node.func
    if isinstance(f, ast.Attribute) and f.attr == "create":
        mid = f.value
        return isinstance(mid, ast.Attribute) and mid.attr == "completions"
    return False


def _scan_file(path: Path) -> Set[Hit]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    rel = _rel(path)
    hits: Set[Hit] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(a.name == "openai" or a.name.startswith("openai.") for a in node.names):
                hits.add((rel, node.lineno, "openai_import"))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "openai" or module.startswith("openai."):
                hits.add((rel, node.lineno, "openai_import"))
            elif module == "langchain_openai" or module.startswith("langchain_openai."):
                hits.add((rel, node.lineno, "lc_import"))
            elif module == "langchain.agents" or module.startswith("langchain.agents."):
                hits.add((rel, node.lineno, "lc_import"))
        elif isinstance(node, ast.Call):
            if _is_chat_create(node):
                hits.add((rel, node.lineno, "chat_create"))
            name = _func_name(node)
            if name == "ChatOpenAI":
                hits.add((rel, node.lineno, "chatopenai_ctor"))
            elif name in _SDK_CTOR_FUNCS:
                hits.add((rel, node.lineno, "openai_ctor"))
            elif name in _CHAT_MODEL_FUNCS:
                hits.add((rel, node.lineno, "lc_consumer"))
            elif name in _DIFY_FUNCS:
                hits.add((rel, node.lineno, "dify_call"))
    return hits


def _scan_app() -> Set[Hit]:
    found: Set[Hit] = set()
    for path in _app_sources():
        found |= _scan_file(path)
    return found


def _load() -> dict:
    return json.loads(WHITELIST_PATH.read_text(encoding="utf-8"))


def _entries(data: dict) -> Iterator[dict]:
    for group in data["groups"].values():
        yield from group
    yield from data.get("exemptions", [])


def _declared(data: dict) -> Set[Hit]:
    return {(e["file"], e["line"], e["kind"]) for e in _entries(data)}


def _fmt(hits: Set[Hit]) -> str:
    return "\n".join(f"  {f}:{l}  [{k}]" for f, l, k in sorted(hits)) or "  (无)"


def _source_line(rel: str, lineno: int) -> str:
    lines = (BACKEND / rel).read_text(encoding="utf-8").splitlines()
    if 1 <= lineno <= len(lines):
        return lines[lineno - 1].strip()
    return ""


# ---------------------------------------------------------------------------
# 结构与出口
# ---------------------------------------------------------------------------


class TestWhitelistShape:
    def test_json_shape(self) -> None:
        data = _load()
        assert set(data["groups"]) == set(GROUP_KINDS), "三组存量清单齐备"
        for name, group in data["groups"].items():
            assert group, f"{name} 组不应为空"
            for e in group:
                assert e["kind"] in GROUP_KINDS[name], (
                    f"{e['file']}:{e['line']} kind={e['kind']} 不属于组 {name}"
                )
        for e in _entries(data):
            assert e["kind"] in KINDS, f"未知 kind {e['kind']}"
            assert e.get("code"), f"{e['file']}:{e['line']} 缺 code 记录"

    def test_egress_declared_single_file(self) -> None:
        data = _load()
        assert data["egress"] == [EGRESS], "chat 出口唯一,名单只许这一条"

    def test_egress_is_the_real_egress(self) -> None:
        """出口文件必须持有 `chat.completions.create`,且全 app 只有这一处物理调用点。"""
        hits = _scan_file(BACKEND / EGRESS)
        creates = [h for h in hits if h[2] == "chat_create"]
        assert len(creates) == 1, f"egress 内 chat.completions.create 应恰 1 处,实际 {len(creates)}"
        other = {
            h
            for h in _scan_app()
            if h[2] == "chat_create" and h[0] != EGRESS
        } - _declared(_load())
        assert not other, "egress 之外出现白名单外的 chat.completions.create:\n" + _fmt(other)


# ---------------------------------------------------------------------------
# 收缩对账
# ---------------------------------------------------------------------------


class TestShrinkage:
    def test_no_new_callsites(self) -> None:
        """白名单外新增引用一律红——新代码调 LLM 只能走 LLMClient。"""
        data = _load()
        detected = {h for h in _scan_app() if h[0] != EGRESS}
        extra = detected - _declared(data)
        assert not extra, (
            "发现白名单之外的 LLM 调用/引用点(新增即违规,请改走 "
            "app.services.llm.client.LLMClient,或在对应票记录豁免并同步名单):\n"
            + _fmt(extra)
        )

    def test_no_stale_entries(self) -> None:
        """名单条目对不上实际命中也红:迁走/删除后必须同票缩名单(只许减,清单要同步)。"""
        data = _load()
        detected = {h for h in _scan_app() if h[0] != EGRESS}
        stale = _declared(data) - detected
        assert not stale, (
            "白名单条目已无对应命中(点被迁移/删除或行号漂移?到源文件核实后同步名单):\n"
            + _fmt(stale)
        )

    def test_entry_code_matches_line(self) -> None:
        """file:line 级对账:条目 code 必须出现在记录行上(行号漂移即红)。"""
        data = _load()
        bad = []
        for e in _entries(data):
            actual = _source_line(e["file"], e["line"])
            if e["code"] not in actual:
                bad.append(
                    f"  {e['file']}:{e['line']} 记录 {e['code']!r} / 实际行 {actual!r}"
                    f"(同 kind 现在在 {self._where_else(data, e)})"
                )
        assert not bad, "名单 code 与记录行不符:\n" + "\n".join(bad)

    @staticmethod
    def _where_else(data: dict, entry: dict) -> str:
        """漂移提示:同文件同 kind 现在落在哪些行。"""
        lines = sorted(
            e["line"]
            for e in _entries(data)
            if (e["file"], e["kind"]) == (entry["file"], entry["kind"])
        )
        return ",".join(str(x) for x in lines)
