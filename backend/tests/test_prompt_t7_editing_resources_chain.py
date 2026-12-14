"""T7 编辑链 + 资源链接线测试(Issue #8):editing/resources 分组十宿主。

与 T3/T5/T8 同纪律(spec 测试决策):
- **调用点只断言解析行为与名字绑定**,期望字节由 catalog 事实源 + 数据块组装
  (不复制指令文案字面);白名单关闭态与迁移前逐字节一致的总判据在
  scripts/prompt_render_diff.py 的 `editing.*`/`resources.*`/`jd.*`/`interview.*`
  T7 十二键(基线捕获自未重构代码);真实 registry 开启态复核见
  scripts/test_langfuse_p2_prompts.py(回滚机制钉在本文件,操作面见
  docs/runbook-langfuse.md §四 三板斧;MLflow 时代 p7 演练脚本已随 Issue #21
  净退场删除,历史见 git);
- fake registry 替换 ``loader._fetch_from_registry``,全程不连真实 server;
- **AC2 钉住**:agent 链与 REST 端点共用 dify_queries 两个 builder(T1 已合一),
  loader 化后同一段送 Dify 的文本只挂 `jd.generate_query`/`criteria.generate_query`
  一个户头——端点零改动即被治理(TestNoSecondAccount 从两侧同测);
- **回滚隔离钉住**:新增四分组(jd/criteria/editing/resources)与已在名单的
  interview 互不牵连,白名单按分组名首段判定,任一组合移出即该组零网络回兜底;
- 记忆块仍是数据槽:`{{memory_section}}` 的值 = 调用方
  `_format_memory_for_prompt` 的整段成品(含 `fragments.memory_header`),
  片段本身不烘焙进本组模板(ADR 0003)。
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from uuid import UUID

import pytest

from app.core.config import settings
from app.prompts import loader
from app.prompts.catalog import (
    CRITERIA_GENERATE_QUERY,
    EDITING_CRITERIA_REQUEST_PARSE,
    EDITING_CRITERIA_REWRITE,
    EDITING_JD_REWRITE,
    EDITING_JD_REQUEST_PARSE,
    INTERVIEW_CANDIDATE_RESOLVE,
    INTERVIEW_PLAN_QUERY,
    JD_GENERATE_QUERY,
    JD_PARSE_REQUIREMENTS,
    PROMPTS,
    RESOURCES_DELETE_REQUEST_PARSE,
)
from app.prompts.dify_queries import (
    CRITERIA_GENERATE_QUERY_USER,
    JD_GENERATE_QUERY_USER,
    build_jd_query,
    build_scoring_criteria_query,
)
from app.prompts.editing import (
    EDITING_CRITERIA_REQUEST_PARSE_USER,
    EDITING_CRITERIA_REWRITE_USER,
    EDITING_JD_REQUEST_PARSE_USER,
    EDITING_JD_REWRITE_USER,
)
from app.prompts.fragments import MEMORY_HEADER
from app.prompts.interview import (
    INTERVIEW_CANDIDATE_RESOLVE_USER,
    INTERVIEW_PLAN_QUERY_USER,
)
from app.prompts.loader import (
    SOURCE_FALLBACK,
    _RegistryPrompt,
    clear_prompt_cache,
    load_prompt,
)
from app.prompts.resources import (
    JD_PARSE_REQUIREMENTS_USER,
    RESOURCES_DELETE_REQUEST_PARSE_USER,
)

# ---- 样本数据(与 scripts/prompt_render_diff.py T7 节同输入) ----

MEM = "用户: 帮我生成JD\n助手: 好的，已完成"
JD_CONTENT = "岗位：后端工程师\n职责：…\n要求：…"
EDIT_JD_MSG = "把上次那个后端工程师 JD 的薪资改成 35-60K，地点改为长沙"
EDIT_CRITERIA_MSG = "评分标准里项目经验占比调到 40%"
REWRITE_INSTRUCTIONS = "把薪资改成 35-60K，并补充 K8s 技能要求"
DELETE_MSG = "删掉刚才生成的后端工程师 JD"
REQUIREMENTS_TEXT = "招一名杭州后端工程师，3年以上经验，本科，30-50K，会Python和Go"
RESOLVE_MSG = "给张三生成面试计划"
CAND_A = "11111111-1111-1111-1111-111111111111"
CAND_B = "22222222-2222-2222-2222-222222222222"
CANDIDATES = [
    {"id": CAND_A, "name": "张三", "filename": "zhangsan.pdf", "position": "后端工程师", "score": 82},
    {"id": CAND_B, "name": None, "filename": "lisi.pdf", "position": None, "score": None},
]
CANDIDATE_TEXT = (
    f"- id={CAND_A}；姓名=张三；文件=zhangsan.pdf；岗位=后端工程师；分数=82\n"
    f"- id={CAND_B}；姓名=未提取；文件=lisi.pdf；岗位=未提及；分数=未评分"
)
PARSE_FIELDS = {
    "job_title": "后端工程师",
    "department": "研发部",
    "location": "杭州",
    "salary": "30-50K",
    "experience": "3年+",
    "education": "本科",
    "skills": ["Python", "Go"],
}

BACKEND = Path(__file__).resolve().parents[1]

T7_NAMES = {
    EDITING_JD_REQUEST_PARSE: ("app/prompts/editing.py", {"memory_section", "message"}),
    EDITING_CRITERIA_REQUEST_PARSE: ("app/prompts/editing.py", {"memory_section", "message"}),
    EDITING_JD_REWRITE: ("app/prompts/editing.py", {"original_content", "edit_instructions"}),
    EDITING_CRITERIA_REWRITE: ("app/prompts/editing.py", {"original_content", "edit_instructions"}),
    RESOURCES_DELETE_REQUEST_PARSE: ("app/prompts/resources.py", {"message"}),
    JD_PARSE_REQUIREMENTS: ("app/prompts/resources.py", {"memory_section", "text"}),
    JD_GENERATE_QUERY: ("app/prompts/dify_queries.py", {"requirements", "label_lines"}),
    CRITERIA_GENERATE_QUERY: ("app/prompts/dify_queries.py", {"jd_content", "label_lines"}),
    INTERVIEW_PLAN_QUERY: ("app/prompts/interview.py", set()),
    INTERVIEW_CANDIDATE_RESOLVE: (
        "app/prompts/interview.py", {"memory_section", "message", "candidate_list"},
    ),
}


def fill(template: str, **kw) -> str:
    for k, v in kw.items():
        template = template.replace("{{%s}}" % k, str(v))
    return template


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """钉死配置与缓存:不继承本机 .env,T7 分组白名单默认关闭,零串扰。"""
    monkeypatch.delenv(loader.PROMPT_PIN_ENV, raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_GROUPS", "", raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_LABEL", "production", raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_CACHE_TTL_SECONDS", 60, raising=False)
    clear_prompt_cache()
    yield
    clear_prompt_cache()


def enable(monkeypatch, groups: str):
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_GROUPS", groups, raising=False)


def install_fakes(monkeypatch, by_name: dict):
    """按名字返回 registry 载荷(或异常实例则抛出);返回 calls 记录。"""
    calls: list = []

    def _fetch(name, alias):
        calls.append((name, alias))
        if name not in by_name:  # 未布 fake 的名字按"registry 失联"处理→回退兜底
            raise KeyError(f"fake registry 无此名字: {name}")
        result = by_name[name]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(loader, "_fetch_from_registry", _fetch)
    return calls


# ---- AgentService 调用点桩(离线:不触库、不连 Dify,LLM 只记录 prompt) ----


def make_agent(reply: str = "{}"):
    from app.services.agent_service import AgentService
    from app.services.requirement_parser import RequirementParser

    seen: dict = {}

    class _LLM:
        async def generate_response(self, message=None, **kwargs):
            seen["prompt"] = message
            return reply

    llm = _LLM()
    agent = object.__new__(AgentService)
    agent.db = None
    agent.llm_service = llm
    # #38:parse 实现随迁 requirement_parser(生产走 strict json_schema)。本文件的
    # 字节判据是「渲染进 LLM 通道的 prompt」,给注入面挂同一无线程 legacy 通道——
    # 渲染仍走宿主 builder,strict 出口由 T9/requirement_parser 钉测覆盖。
    agent.requirement_parser = RequirementParser(llm_service=llm, channel="legacy")
    return agent, seen


def make_resolve_agent(reply: str, candidates: list):
    agent, seen = make_agent(reply)

    async def _recent(user_id, limit: int = 50):
        return candidates

    agent._recent_resume_candidates = _recent
    return agent, seen


# ---- 事实源模板:登记形状 + 槽位集 + 数据块不烘焙 ----


class TestTemplateShapes:
    def test_names_registered_single_user_shape(self):
        """十宿主:名字两级、分组正确、均为单条 user message、事实源文件就位。"""
        for name, (source, slots) in T7_NAMES.items():
            assert name in PROMPTS
            assert loader.prompt_group(name) in {"jd", "criteria", "editing", "resources", "interview"}
            spec = PROMPTS[name]
            assert spec.source_path == source
            assert [m["role"] for m in spec.template] == ["user"]
            assert set(loader._declared_slots(spec.template)) == slots
            resolved = load_prompt(name)
            assert resolved.source == SOURCE_FALLBACK  # hermetic 关闭态直通

    def test_groups_new_four_plus_interview(self):
        """分组覆盖 AC"独立回滚"前提:新四组各自成套,interview 两宿主并入既有组。"""
        groups = {loader.prompt_group(n) for n in T7_NAMES}
        assert groups == {"editing", "resources", "jd", "criteria", "interview"}
        assert loader.prompt_group(JD_PARSE_REQUIREMENTS) == "jd"
        assert loader.prompt_group(INTERVIEW_CANDIDATE_RESOLVE) == "interview"

    def test_memory_hosts_embed_adjacent_slot(self):
        """记忆块整段顶在前导句与"当前用户消息/用户需求"行之间:
        迁移前 f-string 拼接形状 = "{{memory_section}}当前用户消息：{{message}}"。"""
        assert "{{memory_section}}当前用户消息：{{message}}" in EDITING_JD_REQUEST_PARSE_USER
        assert "{{memory_section}}当前用户消息：{{message}}" in EDITING_CRITERIA_REQUEST_PARSE_USER
        assert "{{memory_section}}用户需求：{{text}}" in JD_PARSE_REQUIREMENTS_USER
        assert (
            "{{memory_section}}当前用户消息：{{message}}\n\n已评分候选人列表：\n{{candidate_list}}"
            in INTERVIEW_CANDIDATE_RESOLVE_USER
        )

    def test_memory_header_not_baked(self):
        """fragments.memory_header 属独立资产:本组模板只留 {{memory_section}} 槽。"""
        for name, _ in T7_NAMES.items():
            joined = "".join(m["content"] for m in PROMPTS[name].template)
            assert MEMORY_HEADER not in joined, f"memory_header 被烘焙进了 {name}"

    def test_rewrite_hosts_data_adjacency(self):
        """重写两宿主:数据块紧跟标头行,模板无分支(原 JD/用户修改要求两段都在)。"""
        assert "原 JD：\n{{original_content}}\n\n用户修改要求：\n{{edit_instructions}}" in EDITING_JD_REWRITE_USER
        assert (
            "原评分标准：\n{{original_content}}\n\n用户修改要求：\n{{edit_instructions}}"
            in EDITING_CRITERIA_REWRITE_USER
        )

    def test_json_literals_use_single_braces(self):
        """返回格式示例的 JSON 花括号是单括号字面,不与 {{slot}} 语法相撞。"""
        assert '{"keyword":null,"changes":null}' in EDITING_CRITERIA_REQUEST_PARSE_USER
        assert '"status": "no_specific/matched/no_match/ambiguous"' in INTERVIEW_CANDIDATE_RESOLVE_USER
        assert '"resource_type":"jd|resume|interview|exam|unknown"' in RESOURCES_DELETE_REQUEST_PARSE_USER

    def test_generate_query_slot_shapes(self):
        """两个 Dify query 骨架:标签行整段走 {{label_lines}} 块值,无标签时为空串。

        jd 骨架引导锚 = PR #15 优化后的 Markdown 结构版(旧单句引导已退役为
        dify_queries.py 里的对照注释),需求数据块锚 【招聘需求】 全 catalog 唯一。"""
        assert "{{requirements}}{{label_lines}}" in JD_GENERATE_QUERY_USER
        assert JD_GENERATE_QUERY_USER.lstrip().startswith("# 角色")
        assert "【招聘需求】\n{{requirements}}{{label_lines}}" in JD_GENERATE_QUERY_USER
        assert (
            "总分100分。\n\n{{jd_content}}\n\n请包含技能匹配" in CRITERIA_GENERATE_QUERY_USER
        )
        assert "请包含技能匹配、工作经验、教育背景、项目经验、加分项和淘汰项，并给出可操作的分值区间。{{label_lines}}" in (
            CRITERIA_GENERATE_QUERY_USER
        )

    def test_plan_query_zero_slot_static(self):
        assert loader._declared_slots(PROMPTS[INTERVIEW_PLAN_QUERY].template) == set()
        assert INTERVIEW_PLAN_QUERY_USER == "请根据候选人简历、JD要求和简历评分结果生成一份结构化面试计划。"


# ---- 调用点:白名单关闭态 = 事实源组装,零网络 ----


class TestCallSiteOffWhitelist:
    def test_editing_jd_parse_bytes_mem_and_nomem(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        agent, seen = make_agent('{"keyword":"后端工程师","changes":"薪资改为35-60K"}')
        for memory in (MEM, ""):
            asyncio.run(agent._parse_jd_edit_request(EDIT_JD_MSG, memory))
            assert seen["prompt"] == fill(
                EDITING_JD_REQUEST_PARSE_USER,
                memory_section=agent._format_memory_for_prompt(memory),
                message=EDIT_JD_MSG,
            )
        assert calls == []

    def test_editing_criteria_parse_bytes(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        agent, seen = make_agent('{"keyword":"项目经验","changes":"占比调到40%"}')
        for memory in (MEM, ""):
            asyncio.run(agent._parse_criteria_edit_request(EDIT_CRITERIA_MSG, memory))
            assert seen["prompt"] == fill(
                EDITING_CRITERIA_REQUEST_PARSE_USER,
                memory_section=agent._format_memory_for_prompt(memory),
                message=EDIT_CRITERIA_MSG,
            )
        assert calls == []

    def test_rewrite_bytes(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        for name, template in (
            ("_rewrite_jd_content", EDITING_JD_REWRITE_USER),
            ("_rewrite_criteria_content", EDITING_CRITERIA_REWRITE_USER),
        ):
            agent, seen = make_agent("修改后的正文首行\n其余保持原样")
            asyncio.run(getattr(agent, name)(JD_CONTENT, REWRITE_INSTRUCTIONS))
            assert seen["prompt"] == fill(
                template, original_content=JD_CONTENT, edit_instructions=REWRITE_INSTRUCTIONS
            )
        assert calls == []

    def test_delete_parse_bytes(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        agent, seen = make_agent(
            '{"resource_type":"jd","keyword":"后端工程师","context_reference":true,'
            '"latest":false,"delete_all":false,"confirm_context_low_scores":false}'
        )
        asyncio.run(agent._parse_delete_request(DELETE_MSG))
        assert seen["prompt"] == fill(RESOURCES_DELETE_REQUEST_PARSE_USER, message=DELETE_MSG)
        assert calls == []

    def test_requirements_parse_bytes_mem_and_nomem(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        agent, seen = make_agent(
            '{"job_title":"后端工程师","location":"杭州","salary":"30-50K","skills":["Python","Go"]}'
        )
        for memory in (MEM, ""):
            asyncio.run(agent._parse_requirements(REQUIREMENTS_TEXT, "conv-t7", memory))
            assert seen["prompt"] == fill(
                JD_PARSE_REQUIREMENTS_USER,
                memory_section=agent._format_memory_for_prompt(memory),
                text=REQUIREMENTS_TEXT,
            )
        assert calls == []

    def test_candidate_resolve_bytes_with_and_without_memory(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        agent, seen = make_resolve_agent('{"status":"no_specific"}', CANDIDATES)
        for memory in (MEM, ""):
            asyncio.run(agent._resolve_interview_candidate(
                RESOLVE_MSG, UUID("33333333-3333-3333-3333-333333333333"), memory
            ))
            assert seen["prompt"] == fill(
                INTERVIEW_CANDIDATE_RESOLVE_USER,
                memory_section=agent._format_memory_for_prompt(memory),
                message=RESOLVE_MSG,
                candidate_list=CANDIDATE_TEXT,
            )
        assert calls == []

    def test_candidate_resolve_empty_list_placeholder(self, monkeypatch):
        """无候选人:列表块 = "无已评分候选人"字面,仍经同一槽注入。"""
        calls = install_fakes(monkeypatch, {})
        agent, seen = make_resolve_agent('{"status":"no_specific"}', [])
        asyncio.run(agent._resolve_interview_candidate(RESOLVE_MSG, UUID(int=3), MEM))
        assert seen["prompt"] == fill(
            INTERVIEW_CANDIDATE_RESOLVE_USER,
            memory_section=agent._format_memory_for_prompt(MEM),
            message=RESOLVE_MSG,
            candidate_list="无已评分候选人",
        )
        assert calls == []

    def test_plan_query_bytes(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        agent, _ = make_agent()
        assert agent._build_interview_plan_query() == INTERVIEW_PLAN_QUERY_USER
        assert calls == []

    def test_jd_generate_query_bytes(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        fields = {"岗位名称": "后端工程师", "部门": "", "薪资范围": None, "技能要求": "Python、Go"}
        assert build_jd_query(REQUIREMENTS_TEXT, fields) == fill(
            JD_GENERATE_QUERY_USER, requirements=REQUIREMENTS_TEXT,
            label_lines="\n岗位名称：后端工程师\n技能要求：Python、Go",
        )
        # 全空标签:无尾随换行
        assert build_jd_query(REQUIREMENTS_TEXT, {"部门": None}) == fill(
            JD_GENERATE_QUERY_USER, requirements=REQUIREMENTS_TEXT, label_lines=""
        )
        assert calls == []

    def test_criteria_generate_query_bytes(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        assert build_scoring_criteria_query(JD_CONTENT) == fill(
            CRITERIA_GENERATE_QUERY_USER, jd_content=JD_CONTENT, label_lines=""
        )
        assert build_scoring_criteria_query(JD_CONTENT, {"岗位名称": "后端工程师", "经验要求": ""}) == fill(
            CRITERIA_GENERATE_QUERY_USER, jd_content=JD_CONTENT, label_lines="\n岗位名称：后端工程师"
        )
        # 空 JD 数据块:骨架两侧换行原样保留(与迁移前 "\n".join 一致)
        assert build_scoring_criteria_query("", {}) == fill(
            CRITERIA_GENERATE_QUERY_USER, jd_content="", label_lines=""
        )
        assert calls == []

    def test_resources_chain_hosts_delegate_to_shared_builders(self, monkeypatch):
        """chain 侧 _build_jd_query/_build_scoring_criteria_query 序列化后走同名 builder。"""
        calls = install_fakes(monkeypatch, {})
        agent, _ = make_agent()
        assert agent._build_jd_query("招一名后端工程师", PARSE_FIELDS) == fill(
            JD_GENERATE_QUERY_USER, requirements="招一名后端工程师",
            label_lines="\n岗位名称：后端工程师\n部门：研发部\n工作地点：杭州\n薪资范围：30-50K\n"
                        "经验要求：3年+\n学历要求：本科\n技能要求：Python、Go",
        )
        assert agent._build_scoring_criteria_query(JD_CONTENT) == fill(
            CRITERIA_GENERATE_QUERY_USER, jd_content=JD_CONTENT, label_lines=""
        )
        assert calls == []


# ---- AC2:端点与 agent 链同名注册、无第二户头 ----


class TestNoSecondAccount:
    def test_catalog_has_exactly_one_account_per_lead(self):
        """引导句在 catalog 里只挂一个户头(generate 两骨架各自唯一)。"""
        def _joined(name):
            template = PROMPTS[name].template
            if isinstance(template, list):
                return "".join(m["content"] for m in template)
            return str(template)  # 片段类 str 模板(fragments.memory_header)

        jd_leads = [n for n in PROMPTS if "【招聘需求】" in _joined(n)]
        cr_leads = [n for n in PROMPTS if "生成简历初筛评分标准，总分100分" in _joined(n)]
        assert jd_leads == [JD_GENERATE_QUERY]
        assert cr_leads == [CRITERIA_GENERATE_QUERY]

    def test_endpoint_and_chain_share_registry_hit(self, monkeypatch):
        """开启 jd 分组:端点 generate-jd 与链 _build_jd_query 同时吃到 registry 版,
        且都只取 `jd.generate_query` 一个名字(端点零改动即被治理)。"""
        import app.api.v1.endpoints.hr_workflows as hwe
        from app.schemas.job_description import JDGenerateRequest

        queries: list = []

        class _Dify:
            def __init__(self, *a, **k):
                pass

            async def call_workflow_sync(self, workflow_type=None, query=None,
                                         conversation_id=None, additional_inputs=None):
                queries.append(query)
                return {"answer": "x"}

        monkeypatch.setattr(hwe, "DifyService", _Dify)
        # 骨架以 \n 开头(PR #15 结构版),标记直接前缀化,startswith 判据不依赖引导句位置
        marked = "【v2】" + JD_GENERATE_QUERY_USER
        calls = install_fakes(monkeypatch, {
            JD_GENERATE_QUERY: _RegistryPrompt(version=2, prompt=[{"role": "user", "content": marked}]),
        })
        enable(monkeypatch, "jd")
        asyncio.run(hwe.generate_job_description(
            JDGenerateRequest(requirements="3年经验，会Python和Go", position_title="后端工程师",
                              department="研发部", experience_level="3年", stream=False),
            current_user=None, db=None,
        ))
        assert queries[0].startswith("【v2】")
        agent, _ = make_agent()
        chain_out = agent._build_jd_query("招一名后端工程师", {})
        assert chain_out.startswith("【v2】")
        assert {name for name, _ in calls} == {JD_GENERATE_QUERY}


# ---- 调用点:registry 命中绑对名字、按 registry 版本渲染 ----


class TestCallSiteRegistryHit:
    def _user(self, template: str):
        return [{"role": "user", "content": template}]

    def _marked(self, template: str, lead: str, tag: str) -> str:
        return template.replace(lead, f"{tag}{lead}")

    def test_editing_hosts_bind_own_names(self, monkeypatch):
        fakes = {
            EDITING_JD_REQUEST_PARSE: _RegistryPrompt(version=2, prompt=self._user(self._marked(
                EDITING_JD_REQUEST_PARSE_USER, "你是 HR Agent 的 JD 修改请求解析器", "【e2】"))),
            EDITING_CRITERIA_REQUEST_PARSE: _RegistryPrompt(version=3, prompt=self._user(self._marked(
                EDITING_CRITERIA_REQUEST_PARSE_USER, "你是 HR Agent 的评分标准修改请求解析器", "【c3】"))),
            EDITING_JD_REWRITE: _RegistryPrompt(version=4, prompt=self._user(self._marked(
                EDITING_JD_REWRITE_USER, "你是专业招聘 JD 编辑器", "【r4】"))),
            EDITING_CRITERIA_REWRITE: _RegistryPrompt(version=5, prompt=self._user(self._marked(
                EDITING_CRITERIA_REWRITE_USER, "你是专业简历评分标准编辑器", "【s5】"))),
        }
        calls = install_fakes(monkeypatch, fakes)
        enable(monkeypatch, "editing")

        agent, seen = make_agent('{"keyword":"x","changes":"y"}')
        asyncio.run(agent._parse_jd_edit_request(EDIT_JD_MSG, MEM))
        assert seen["prompt"].startswith("【e2】")
        assert MEM in seen["prompt"]  # 数据块仍由调用方注入

        agent, seen = make_agent('{"keyword":"x","changes":"y"}')
        asyncio.run(agent._parse_criteria_edit_request(EDIT_CRITERIA_MSG, ""))
        assert seen["prompt"].startswith("【c3】")

        agent, seen = make_agent("改后正文")
        asyncio.run(agent._rewrite_jd_content(JD_CONTENT, REWRITE_INSTRUCTIONS))
        assert seen["prompt"].startswith("【r4】")

        agent, seen = make_agent("改后正文")
        asyncio.run(agent._rewrite_criteria_content(JD_CONTENT, REWRITE_INSTRUCTIONS))
        assert seen["prompt"].startswith("【s5】")

        assert calls == [
            (EDITING_JD_REQUEST_PARSE, "production"),
            (EDITING_CRITERIA_REQUEST_PARSE, "production"),
            (EDITING_JD_REWRITE, "production"),
            (EDITING_CRITERIA_REWRITE, "production"),
        ]

    def test_resources_and_jd_hosts_bind_own_names(self, monkeypatch):
        fakes = {
            RESOURCES_DELETE_REQUEST_PARSE: _RegistryPrompt(version=2, prompt=self._user(self._marked(
                RESOURCES_DELETE_REQUEST_PARSE_USER, "你是 HR Agent 的删除请求解析器", "【d2】"))),
            JD_PARSE_REQUIREMENTS: _RegistryPrompt(version=6, prompt=self._user(self._marked(
                JD_PARSE_REQUIREMENTS_USER, "你是招聘需求解析器", "【p6】"))),
        }
        calls = install_fakes(monkeypatch, fakes)
        enable(monkeypatch, "resources,jd")

        agent, seen = make_agent('{"resource_type":"jd","keyword":"x"}')
        asyncio.run(agent._parse_delete_request(DELETE_MSG))
        assert seen["prompt"].startswith("【d2】")

        agent, seen = make_agent('{"job_title":"后端工程师"}')
        asyncio.run(agent._parse_requirements(REQUIREMENTS_TEXT, None, MEM))
        assert seen["prompt"].startswith("【p6】")
        assert REQUIREMENTS_TEXT in seen["prompt"]
        assert calls == [
            (RESOURCES_DELETE_REQUEST_PARSE, "production"),
            (JD_PARSE_REQUIREMENTS, "production"),
        ]

    def test_interview_t7_hosts_bind_own_names(self, monkeypatch):
        fakes = {
            INTERVIEW_PLAN_QUERY: _RegistryPrompt(version=2, prompt=self._user(
                "【q2】请根据候选人简历、JD要求和简历评分结果生成一份结构化面试计划。")),
            INTERVIEW_CANDIDATE_RESOLVE: _RegistryPrompt(version=3, prompt=self._user(self._marked(
                INTERVIEW_CANDIDATE_RESOLVE_USER, "你是 HR Agent 的候选人解析器", "【h3】"))),
        }
        calls = install_fakes(monkeypatch, fakes)
        enable(monkeypatch, "interview")

        agent, _ = make_agent()
        assert agent._build_interview_plan_query() == "【q2】请根据候选人简历、JD要求和简历评分结果生成一份结构化面试计划。"
        agent, seen = make_resolve_agent('{"status":"no_specific"}', CANDIDATES)
        asyncio.run(agent._resolve_interview_candidate(RESOLVE_MSG, UUID(int=3), MEM))
        assert seen["prompt"].startswith("【h3】")
        assert CANDIDATE_TEXT in seen["prompt"]
        assert calls == [
            (INTERVIEW_PLAN_QUERY, "production"),
            (INTERVIEW_CANDIDATE_RESOLVE, "production"),
        ]

    def test_criteria_generate_binds_own_name(self, monkeypatch):
        marked = self._marked(CRITERIA_GENERATE_QUERY_USER, "请基于以下JD内容", "【v7】")
        calls = install_fakes(monkeypatch, {
            CRITERIA_GENERATE_QUERY: _RegistryPrompt(version=7, prompt=self._user(marked)),
        })
        enable(monkeypatch, "criteria")
        out = build_scoring_criteria_query(JD_CONTENT, {"岗位名称": "后端工程师"})
        assert out.startswith("【v7】")
        assert "岗位名称：后端工程师" in out
        assert calls == [(CRITERIA_GENERATE_QUERY, "production")]


# ---- 分组回滚隔离:白名单按分组启用/停用 ----


class TestGroupRollbackIsolation:
    def test_editing_only_leaves_other_t7_groups_off(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        enable(monkeypatch, "editing")
        agent, _ = make_agent('{"resource_type":"jd","keyword":"x"}')
        asyncio.run(agent._parse_delete_request(DELETE_MSG))
        asyncio.run(agent._parse_requirements(REQUIREMENTS_TEXT, None, MEM))
        build_jd_query(REQUIREMENTS_TEXT, {"岗位名称": "后端工程师"})
        build_scoring_criteria_query(JD_CONTENT)
        agent._build_interview_plan_query()
        assert calls == []

    def test_jd_criteria_only_leaves_editing_resources_off(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        enable(monkeypatch, "jd,criteria")
        agent, _ = make_agent('{"keyword":"x","changes":"y"}')
        asyncio.run(agent._parse_jd_edit_request(EDIT_JD_MSG, MEM))
        asyncio.run(agent._parse_criteria_edit_request(EDIT_CRITERIA_MSG, MEM))
        asyncio.run(agent._rewrite_jd_content(JD_CONTENT, REWRITE_INSTRUCTIONS))
        asyncio.run(agent._parse_delete_request(DELETE_MSG))
        assert calls == []
        build_jd_query(REQUIREMENTS_TEXT, {})
        build_scoring_criteria_query(JD_CONTENT)
        assert calls == [(JD_GENERATE_QUERY, "production"), (CRITERIA_GENERATE_QUERY, "production")]

    def test_interview_group_isolation(self, monkeypatch):
        """interview 组开关只牵 interview.* 两宿主,不动 jd/criteria/editing/resources。"""
        calls = install_fakes(monkeypatch, {})
        enable(monkeypatch, "interview")
        agent, _ = make_agent()
        agent._build_interview_plan_query()
        asyncio.run(agent._parse_jd_edit_request(EDIT_JD_MSG, ""))
        build_jd_query(REQUIREMENTS_TEXT, {})
        assert calls == [(INTERVIEW_PLAN_QUERY, "production")]

    def test_whitelist_full_open_falls_back_on_unreachable(self, monkeypatch, caplog):
        """整组开但 registry 失联:WARNING + 兜底,请求不中断(ADR 0002 纪律)。"""
        agent, seen = make_agent('{"keyword":"x","changes":"y"}')
        enable(monkeypatch, "jd,criteria,editing,resources,interview")
        install_fakes(monkeypatch, {
            n: ConnectionError("server down")
            for n in (
                EDITING_JD_REQUEST_PARSE, EDITING_CRITERIA_REQUEST_PARSE,
                EDITING_JD_REWRITE, EDITING_CRITERIA_REWRITE,
                RESOURCES_DELETE_REQUEST_PARSE, JD_PARSE_REQUIREMENTS,
                JD_GENERATE_QUERY, CRITERIA_GENERATE_QUERY,
                INTERVIEW_PLAN_QUERY, INTERVIEW_CANDIDATE_RESOLVE,
            )
        })
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            asyncio.run(agent._parse_jd_edit_request(EDIT_JD_MSG, MEM))
            assert seen["prompt"] == fill(
                EDITING_JD_REQUEST_PARSE_USER,
                memory_section=agent._format_memory_for_prompt(MEM),
                message=EDIT_JD_MSG,
            )
            assert agent._build_interview_plan_query() == INTERVIEW_PLAN_QUERY_USER
        assert any("Prompt registry 解析失败" in r.getMessage() for r in caplog.records)

    def test_group_removal_rolls_back_within_new_groups(self, monkeypatch):
        """先开 editing 吃到 registry 版,再把 editing 移出名单:同一调用点立刻回兜底字节
        (缓存按启用态失效,回滚 ≤TTL 在 p7 真实环境脚本复核,这里验名单判定本身)。"""
        marked = EDITING_CRITERIA_REWRITE_USER.replace("你是专业简历评分标准编辑器", "【v9】你是专业简历评分标准编辑器")
        calls = install_fakes(monkeypatch, {
            EDITING_CRITERIA_REWRITE: _RegistryPrompt(version=9, prompt=[
                {"role": "user", "content": marked}]),
        })
        enable(monkeypatch, "editing")
        agent, seen = make_agent("改后正文")
        asyncio.run(agent._rewrite_criteria_content(JD_CONTENT, REWRITE_INSTRUCTIONS))
        assert seen["prompt"].startswith("【v9】")
        enable(monkeypatch, "")  # 从白名单移出 editing
        asyncio.run(agent._rewrite_criteria_content(JD_CONTENT, REWRITE_INSTRUCTIONS))
        assert seen["prompt"] == fill(
            EDITING_CRITERIA_REWRITE_USER,
            original_content=JD_CONTENT, edit_instructions=REWRITE_INSTRUCTIONS,
        )
        assert calls == [(EDITING_CRITERIA_REWRITE, "production")]  # 移出后零网络


# ---- 形状守卫:registry 版被改坏 → WARNING + 兜底重渲染 ----


class TestShapeGuards:
    def _user(self, template: str):
        return [{"role": "user", "content": template}]

    def test_missing_slot_falls_back(self, monkeypatch, caplog):
        """registry 版删掉 {{candidate_list}} 槽:列表数据不静默丢,回退兜底渲染。"""
        truncated = INTERVIEW_CANDIDATE_RESOLVE_USER.replace("{{candidate_list}}", "")
        calls = install_fakes(monkeypatch, {
            INTERVIEW_CANDIDATE_RESOLVE: _RegistryPrompt(version=9, prompt=self._user(truncated)),
        })
        enable(monkeypatch, "interview")
        agent, seen = make_resolve_agent('{"status":"no_specific"}', CANDIDATES)
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            asyncio.run(agent._resolve_interview_candidate(RESOLVE_MSG, UUID(int=3), ""))
        assert seen["prompt"] == fill(
            INTERVIEW_CANDIDATE_RESOLVE_USER,
            memory_section=agent._format_memory_for_prompt(""),
            message=RESOLVE_MSG, candidate_list=CANDIDATE_TEXT,
        )
        assert any("形状不符" in r.getMessage() and INTERVIEW_CANDIDATE_RESOLVE in r.getMessage()
                   for r in caplog.records)
        assert calls == [(INTERVIEW_CANDIDATE_RESOLVE, "production")]

    def test_extra_message_shape_falls_back(self, monkeypatch, caplog):
        """registry 版多出 system 消息:单条 user 形状守卫回退。"""
        install_fakes(monkeypatch, {
            EDITING_JD_REWRITE: _RegistryPrompt(version=3, prompt=[
                {"role": "system", "content": "多余的一条"},
                {"role": "user", "content": EDITING_JD_REWRITE_USER},
            ]),
        })
        enable(monkeypatch, "editing")
        agent, seen = make_agent("改后正文")
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            asyncio.run(agent._rewrite_jd_content(JD_CONTENT, REWRITE_INSTRUCTIONS))
        assert seen["prompt"] == fill(
            EDITING_JD_REWRITE_USER, original_content=JD_CONTENT,
            edit_instructions=REWRITE_INSTRUCTIONS,
        )
        assert any("形状不符" in r.getMessage() for r in caplog.records)

    def test_registry_extra_slot_falls_back(self, monkeypatch, caplog):
        """registry 版多出调用方永远不会提供的槽:同样回退,防"半渲染"文本送出。"""
        install_fakes(monkeypatch, {
            RESOURCES_DELETE_REQUEST_PARSE: _RegistryPrompt(version=2, prompt=self._user(
                RESOURCES_DELETE_REQUEST_PARSE_USER + "\n{{unknown_block}}"
            )),
        })
        enable(monkeypatch, "resources")
        agent, seen = make_agent('{"resource_type":"jd","keyword":"x"}')
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            asyncio.run(agent._parse_delete_request(DELETE_MSG))
        assert seen["prompt"] == fill(RESOURCES_DELETE_REQUEST_PARSE_USER, message=DELETE_MSG)
        assert any("形状不符" in r.getMessage() for r in caplog.records)

    def test_data_with_braces_survives(self, monkeypatch):
        """用户输入含 {{...}}/{...} 字面:单遍替换不回扫,原样送出不炸。"""
        calls = install_fakes(monkeypatch, {})
        agent, seen = make_agent("改后正文")
        tricky = '把 JD 改成 {{not_a_slot}} 与 {"job_title":"x"} 的样子'
        asyncio.run(agent._rewrite_jd_content(JD_CONTENT, tricky))
        assert "{{not_a_slot}}" in seen["prompt"]
        assert '{"job_title":"x"}' in seen["prompt"]
        assert calls == []


# ---- 结构性防回潮:指令句式的唯一定义处 ----


class TestStructuralLiterals:
    LEADS = [
        ("你是 HR Agent 的 JD 修改请求解析器", "app/prompts/editing.py"),
        ("你是 HR Agent 的评分标准修改请求解析器", "app/prompts/editing.py"),
        ("你是专业招聘 JD 编辑器", "app/prompts/editing.py"),
        ("你是专业简历评分标准编辑器", "app/prompts/editing.py"),
        ("你是 HR Agent 的删除请求解析器", "app/prompts/resources.py"),
        ("你是招聘需求解析器", "app/prompts/resources.py"),
        ("请基于以下招聘需求生成一份专业、完整、适合发布的中文岗位JD", "app/prompts/dify_queries.py"),
        ("请基于以下JD内容，生成简历初筛评分标准，总分100分", "app/prompts/dify_queries.py"),
        ("请根据候选人简历、JD要求和简历评分结果生成一份结构化面试计划", "app/prompts/interview.py"),
        ("你是 HR Agent 的候选人解析器", "app/prompts/interview.py"),
    ]

    def test_instruction_leads_have_single_home(self):
        hits = {}
        for d in ("app", "skills", "scripts"):
            for p in (BACKEND / d).rglob("*.py"):
                rel = p.relative_to(BACKEND).as_posix()
                try:
                    text = p.read_text(encoding="utf-8")
                except (UnicodeDecodeError, OSError):
                    continue
                for lead, owner in self.LEADS:
                    if lead in text:
                        hits.setdefault(lead, set()).add(rel)
        for lead, owner in self.LEADS:
            assert hits.get(lead, set()) == {owner}, (
                f"句式 {lead!r} 应在且仅在 {owner},实际 {hits.get(lead)}"
            )

    def test_endpoint_legacy_wording_normalized_at_t9(self):
        """端点遗留两文案已由 T9 归一退出 hr_workflows.py:wf4 走 interview.plan_query
        宿主 builder(链侧句式也不回潮,单一户头);归一取舍与预期渲染差异记录在
        docs/prompt-inventory.md T9 节。#38 预期差异:wf1 parse 的宿主渲染下沉到
        requirement_parser(端点 Dify 退场,只绑 service),builder 字面量不再出现在
        hr_workflows.py——单源改钉在 requirement_parser.py。"""
        text = (BACKEND / "app" / "api" / "v1" / "endpoints" / "hr_workflows.py").read_text(encoding="utf-8")
        assert "你是一个招聘助手。请从以下中文需求中提取结构化字段" not in text
        assert "请根据简历和JD要求生成面试方案" not in text
        assert "你是招聘助手。请从用户需求中提取结构化字段" not in text
        assert "你是招聘需求解析器" not in text  # 改写票句式同样只活在 prompt 宿主,端点零内联
        assert "build_jd_parse_requirements_prompt" not in text  # #38:渲染随迁 parser,端点零渲染
        assert "get_default_parser" in text  # 端点唯一绑定面:requirement_parser 单例
        assert "build_interview_plan_query_prompt" in text
        parser_src = (BACKEND / "app" / "services" / "requirement_parser.py").read_text(encoding="utf-8")
        assert "build_jd_parse_requirements_prompt" in parser_src  # 宿主 builder 单源在 parser
