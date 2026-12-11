"""Phase 0 收口测试(Issue #2)。

断言"单一定义在哪、谁引用它"这类结构不变量,不逐字断言各处文案——
合并的措辞取舍记录与行为零 diff 证据见 docs/prompt-inventory.md 与合并说明。
"""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
# 扫描范围与 docs/prompt-inventory.md 一致:app/、skills/、scripts/ 全量;
# tests/ 排除是设计使然——本文件自带被守卫的字面量针脚,自扫必假阳性。
SOURCE_DIRS = (BACKEND / "app", BACKEND / "skills", BACKEND / "scripts")

_MEMORY_PREFIX_RE = re.compile(r"历史对话记忆（[^）]*）")
_EMAIL_LEAD = "请先遵循下面的 SKILL.md 工作流"
_JD_LEAD = "请基于以下招聘需求生成一份专业"
_SCORING_LEAD = "请基于以下JD内容，生成简历初筛评分标准"
_DEAD_JD_LEAD = "请基于给定要求，生成岗位JD"
_DEAD_SCORING_LEAD = "请基于以下JD内容，生成详细的简历评分标准"

MEM = "用户: 帮我生成JD\n助手: 好的，已完成"
MSG = "写一封面试邀约邮件"
SKILL_MD = "SKILL.md 工作流正文"
JD_CONTENT = "岗位：后端工程师\n职责：…"


def _source_files():
    for root in SOURCE_DIRS:
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            yield path


def _files_containing(needle):
    return sorted(
        str(p.relative_to(BACKEND))
        for p in _source_files()
        if needle in p.read_text(encoding="utf-8")
    )


def _files_matching(pattern):
    return sorted(
        str(p.relative_to(BACKEND))
        for p in _source_files()
        if pattern.search(p.read_text(encoding="utf-8"))
    )


class TestMemoryFragment:
    """记忆注入前缀:fragments.memory_header 一处定义,全部注入点走它。"""

    def test_header_defined_in_single_file(self):
        assert _files_matching(_MEMORY_PREFIX_RE) == ["app/prompts/fragments.py"]

    def test_section_renders_header_then_memory(self):
        from app.prompts.fragments import MEMORY_HEADER, build_memory_section

        assert "历史对话记忆" in MEMORY_HEADER
        assert build_memory_section(MEM) == f"{MEMORY_HEADER}\n{MEM}"
        assert build_memory_section("") == ""

    def test_core_format_helper_byte_compatible(self):
        """面试/编辑/解析链的既有渲染必须保持 头+\\n+记忆+\\n\\n 的字节形状。"""
        from app.agent.chains.core import _AgentServiceCoreMixin
        from app.prompts.fragments import MEMORY_HEADER, build_memory_section

        core = object.__new__(_AgentServiceCoreMixin)
        assert core._format_memory_for_prompt(MEM) == f"{MEMORY_HEADER}\n{MEM}\n\n"
        assert core._format_memory_for_prompt(MEM) == build_memory_section(MEM) + "\n\n"
        assert core._format_memory_for_prompt("") == ""


class TestEmailDraftPromptCluster:
    """邮件草稿 prompt:core 流式路径与 skill 脚本共用一处定义(取 skill 版措辞)。"""

    def test_lead_defined_in_single_file(self):
        assert _files_containing(_EMAIL_LEAD) == ["app/prompts/skill_email.py"]

    def test_builder_renders_superset_shape(self):
        from app.prompts.fragments import MEMORY_HEADER
        from app.prompts.skill_email import build_skill_email_draft_prompt

        prompt = build_skill_email_draft_prompt(MSG, MEM, SKILL_MD)
        assert SKILL_MD in prompt
        assert "你是专业 HR。" in prompt
        assert "不要把具体的面试题目发给候选人" in prompt
        assert MEMORY_HEADER in prompt
        assert prompt.endswith(f"用户需求：{MSG}")

        assert MEMORY_HEADER not in build_skill_email_draft_prompt(MSG, "", SKILL_MD)

    def test_skill_script_uses_shared_builder(self):
        import asyncio

        from app.prompts.skill_email import build_skill_email_draft_prompt

        spec = importlib.util.spec_from_file_location(
            "ew_under_test", BACKEND / "skills" / "hr-agent-email" / "scripts" / "email_workflow.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        captured = {}

        class FakeLLM:
            async def generate_response(self, prompt):
                captured["p"] = prompt
                return "主题：T\n正文：B"

        asyncio.run(
            module.run_draft_phase(
                {
                    "llm_service": FakeLLM(),
                    "message": MSG,
                    "memory_context": MEM,
                    "skill_markdown": SKILL_MD,
                    "confirmation_action": "send_email",
                }
            )
        )
        assert captured["p"] == build_skill_email_draft_prompt(MSG, MEM, SKILL_MD)


class TestJdScoringQueryCluster:
    """JD/评分标准生成 query:agent 链与 REST 端点共用一套(取 agent 链措辞)。"""

    def test_leads_defined_in_single_file(self):
        assert _files_containing(_JD_LEAD) == ["app/prompts/dify_queries.py"]
        assert _files_containing(_SCORING_LEAD) == ["app/prompts/dify_queries.py"]

    def test_endpoint_legacy_leads_removed(self):
        assert _files_containing(_DEAD_JD_LEAD) == []
        assert _files_containing(_DEAD_SCORING_LEAD) == []

    def test_resources_builders_delegate(self):
        from app.agent.chains.resources import _AgentServiceResourcesMixin
        from app.prompts.dify_queries import build_jd_query, build_scoring_criteria_query

        res = object.__new__(_AgentServiceResourcesMixin)
        parsed = {
            "job_title": "后端工程师",
            "department": "研发部",
            "location": "杭州",
            "salary": "30-50K",
            "experience": "3年+",
            "education": "本科",
            "skills": ["Python", "Go"],
        }
        assert res._build_jd_query("招一名后端工程师", parsed) == build_jd_query(
            "招一名后端工程师",
            {
                "岗位名称": "后端工程师",
                "部门": "研发部",
                "工作地点": "杭州",
                "薪资范围": "30-50K",
                "经验要求": "3年+",
                "学历要求": "本科",
                "技能要求": "Python、Go",
            },
        )
        assert res._build_scoring_criteria_query(JD_CONTENT) == build_scoring_criteria_query(JD_CONTENT)


class TestDeadPromptsRemoved:
    def test_summarize_text_gone(self):
        from app.services.llm_service import LLMService

        assert not hasattr(LLMService, "summarize_text")

    def test_build_evaluation_prompt_gone(self):
        from app.services.resume_evaluation_service import ResumeEvaluationService

        assert not hasattr(ResumeEvaluationService, "_build_evaluation_prompt")
