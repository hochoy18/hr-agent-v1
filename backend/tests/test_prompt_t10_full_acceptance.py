"""T10 全量验收门(Issue #11 AC1 → #19 换轨):36 个名字全量在册、各有 production、分组账目钉死。

两层:
- 离线账本层(永不跳过):catalog 户头名册/分组派生/全量白名单字符串三处口径
  (.env.example、runbook)互相钉死——T9 评审遗留项"16 组白名单字符串未对 catalog
  派生分组做测试钉死"在此闭环。新增/改名/挪分组必须同步更新本文件与
  docs/prompt-inventory.md 计数核对,验收盘账从此有机械判据;
- 活体审计门(连真实 Langfuse registry,registry 未就绪整体 skip,与一致性门
  同纪律):registry 名册(列表 API)与 catalog 恰好相等(无缺、无游离户头),
  每个名字有 production label 且指向与 Git 事实源同内容的最新版本——ADR 0001
  全量迁移完成的常驻形态(Issue #19:MLflow 别名换 Langfuse label)。

一次性治理闭环演练(改文案→sync→晋升→回滚→漂移报警,含 trace 原生链接)原由
MLflow 时代脚本承担,已随 #21 删除(历史见 git)——Langfuse 时代不建议重跑:平台无
脚本删径清场临时版本,残留会永久污染 latest/@production 账目(判据见 runbook §四);
等价验收 = scripts/test_langfuse_p2_prompts.py(幂等复跑、pin A/B、失联回退,全程
不造临时户头)+ 本文件的两层门。
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from app.prompts.catalog import GLOBAL_SYSTEM, PROMPTS, prompt_group
from app.prompts.fragments import MEMORY_HEADER
from app.prompts.sync import (
    STATUS_IN_SYNC,
    registry_roster,
    template_sha256,
)

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent

# Issue #11 AC1 "检索确认 25 个 name(含 fragments)":spec 早期估算 ~25,盘点收敛后
# 全量迁移完成时为 **36 个**(docs/prompt-inventory.md 三、计数核对)。名册在此钉死:
# 户头是不可变标识符(ADR 0003),增删改名必须显性改动本清单。
FULL_ROSTER = {
    # global ×3
    "global.system", "global.context_wrap", "global.suggestions",
    # fragments ×1
    "fragments.memory_header",
    # router ×2
    "router.react_decision", "router.intent_classify",
    # chat ×1
    "chat.answer_with_memory",
    # rag ×4
    "rag.answer", "rag.general_answer", "rag.kb_routing", "rag.query_enhance",
    # interview ×5
    "interview.speaker_role", "interview.qa_judge", "interview.analysis",
    "interview.plan_query", "interview.candidate_resolve",
    # judge ×1
    "judge.dify_eval",
    # exam ×5
    "exam.generate_query", "exam.generate_query_with_plan", "exam.repair_query",
    "exam.grade_answer", "exam.intent_parse",
    # resume ×3(票 #40 新增结构化维度宿主)
    "resume.jd_auto_match", "resume.evaluate_model", "resume.evaluate_model_structured",
    # email ×1
    "email.skill_draft",
    # jd ×2 / criteria ×1
    "jd.generate_query", "jd.parse_requirements", "criteria.generate_query",
    # editing ×4
    "editing.jd_request_parse", "editing.criteria_request_parse",
    "editing.jd_rewrite", "editing.criteria_rewrite",
    # resources ×1
    "resources.delete_request_parse",
    # kb ×1 / docs ×1
    "kb.document_select", "docs.semantic_split",
}

# 全量白名单(分组是启用最小单位;T9 起十六分组在场=全量迁移完成)。
FULL_GROUPS = (
    "global,fragments,router,chat,rag,interview,judge,exam,resume,email,"
    "jd,criteria,editing,resources,kb,docs"
)

# 分组→户头数(docs/prompt-inventory.md 计数核对同款账目,合计 36)。
GROUP_COUNTS = {
    "global": 3, "fragments": 1, "router": 2, "chat": 1, "rag": 4,
    "interview": 5, "judge": 1, "exam": 5, "resume": 3, "email": 1,
    "jd": 2, "criteria": 1, "editing": 4, "resources": 1, "kb": 1, "docs": 1,
}


def _registry_ready() -> bool:
    """探活兼探"已入库",与 test_prompt_consistency 同判据同 skip 纪律:
    GLOBAL_SYSTEM 的 latest 读不回 = 不可达或一次性入库未跑(Issue #19 延后项),
    在空 registry 上跑全量盘账只会 36 条全红,没有信息量。"""
    try:
        from app.prompts import platform

        client = platform.get_client()
        client.get_prompt(
            GLOBAL_SYSTEM, label="latest", cache_ttl_seconds=0, fetch_timeout_seconds=2.0
        )
        return True
    except Exception:
        return False


class TestCatalogLedger:
    """离线账本:名册、分组派生、白名单字符串三处口径互相钉死(永不跳过)。"""

    def test_roster_matches_catalog_exactly(self):
        """AC1 名册判据:catalog 户头集合与验收盘账逐名相等(含 fragments)。"""
        assert set(PROMPTS) == FULL_ROSTER

    def test_group_counts_match_ledger(self):
        """分组派生账目:每分组户头数与盘点清单一致,总数 36。"""
        assert sum(GROUP_COUNTS.values()) == len(FULL_ROSTER) == len(PROMPTS)
        assert Counter(prompt_group(n) for n in PROMPTS) == GROUP_COUNTS

    def test_fragments_group_is_single_memory_header(self):
        """AC1 点名"含 fragments":片段户头恰一个,即记忆头,且文本可 grep。"""
        frags = {n for n in PROMPTS if prompt_group(n) == "fragments"}
        assert frags == {"fragments.memory_header"}
        assert PROMPTS["fragments.memory_header"].template == MEMORY_HEADER

    def test_group_string_derives_from_catalog(self):
        """白名单字符串与 catalog 派生分组集互为镜像(账实相符的第一步)。"""
        assert {g.strip() for g in FULL_GROUPS.split(",") if g.strip()} == set(GROUP_COUNTS)

    def test_env_example_and_runbook_pin_full_whitelist(self):
        """T9 评审遗留项闭环:.env.example 与 runbook 的全量白名单串必须与本文件
        的 catalog 派生串逐字符相同——改分组名册不更新文档即红,文档抄错即红。"""
        env_example = (BACKEND_ROOT / ".env.example").read_text(encoding="utf-8")
        runbook = (REPO_ROOT / "docs" / "runbook-langfuse.md").read_text(encoding="utf-8")
        assert FULL_GROUPS in env_example, ".env.example 的全量白名单注释与本门失配"
        assert FULL_GROUPS in runbook, "runbook 的分组白名单串与本门失配"


@pytest.mark.skipif("not _registry_ready()", reason="Langfuse registry 未就绪(不可达或未入库):活体盘账跳过(离线账本层仍执行)")
class TestProductionLabelLive:
    """活体审计门:registry 全量户头各有 production label,且指向与 Git 同内容的版本。"""

    def _client(self):
        from app.prompts import platform

        return platform.get_client()

    def test_registry_roster_equals_catalog(self):
        """无缺、无游离:列表 API 盘出的 registry 名册与 catalog 恰好相等
        (ADR 0001 单向镜像;空壳户头(versions 为空)同样视为游离,一并拒绝)。"""
        roster = registry_roster(self._client())
        names = {n for n, meta in roster.items() if getattr(meta, "versions", None)}
        assert names == set(PROMPTS), (
            f"registry 与 catalog 名册不符: 缺 {sorted(set(PROMPTS) - names)} "
            f"游离 {sorted(names - set(PROMPTS))}"
        )

    def test_every_name_has_production_at_catalog_content(self):
        """AC1 判据"各有 production" + 治理闭环终态:label 可解析、版本==最新版
        (无待晋升滞留)、内容与 Git 事实源同 hash(读回落 SDK 缓存旁路 +
        形状归一,与一致性门同一把尺子)。"""
        from app.prompts import platform

        client = self._client()
        offenders = []
        for name in sorted(PROMPTS):
            try:
                prod = platform.get_prompt_raw(client, name, label="production")
                latest = platform.get_prompt_raw(client, name, label="latest")
            except Exception as exc:
                offenders.append(f"{name}: production 不可解析({type(exc).__name__}: {exc})")
                continue
            if int(prod.version) != int(latest.version):
                offenders.append(f"{name}: production v{prod.version} 落后 latest v{latest.version}")
            elif template_sha256(platform.normalize_prompt_payload(prod.prompt)) != \
                    template_sha256(PROMPTS[name].template):
                offenders.append(f"{name}: production v{prod.version} 内容与 Git 事实源不符")
        assert not offenders, "production 盘账异常:\n" + "\n".join("  - " + o for o in offenders)

    def test_consistency_gate_baseline_green(self):
        """AC2 常驻面:全量 36 户 in_sync(与 sync --check 同一实现 run_check)。"""
        from app.prompts.sync import run_check

        findings = run_check()
        offenders = [f for f in findings if f.status != STATUS_IN_SYNC]
        assert len(findings) == len(PROMPTS)
        assert not offenders, "全量体检非绿: " + ", ".join(f.name for f in offenders)
