"""T10 全量验收门(Issue #11 AC1):35 个名字全量在册、各有 @production、分组账目钉死。

两层:
- 离线账本层(永不跳过):catalog 户头名册/分组派生/全量白名单字符串三处口径
  (.env.example、runbook)互相钉死——T9 评审遗留项"16 组白名单字符串未对 catalog
  派生分组做测试钉死"在此闭环。新增/改名/挪分组必须同步更新本文件与
  docs/prompt-inventory.md 计数核对,验收盘账从此有机械判据;
- 活体审计门(连真实 registry,server 不可达整体 skip,与一致性门同纪律):
  registry 户头与 catalog 恰好相等(无缺、无游离户头),每个名字 @production
  已晋升且指向与 Git 事实源同内容的版本——ADR 0001 全量迁移完成的常驻形态。

一次性治理闭环演练(改文案→sync→晋升→回滚→漂移报警,含 trace 版本关联)在
scripts/test_mlflow_p10_full_acceptance_chain.py,证据记录于 Issue #11。
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

import httpx
import pytest

from app.core.config import settings
from app.prompts.catalog import PROMPTS, prompt_group
from app.prompts.fragments import MEMORY_HEADER
from app.prompts.sync import STATUS_IN_SYNC, template_sha256

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent

# Issue #11 AC1 "检索确认 25 个 name(含 fragments)":spec 早期估算 ~25,盘点收敛后
# 全量迁移完成时为 **35 个**(docs/prompt-inventory.md 三、计数核对)。名册在此钉死:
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
    # resume ×2
    "resume.jd_auto_match", "resume.evaluate_model",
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

# 分组→户头数(docs/prompt-inventory.md 计数核对同款账目,合计 35)。
GROUP_COUNTS = {
    "global": 3, "fragments": 1, "router": 2, "chat": 1, "rag": 4,
    "interview": 5, "judge": 1, "exam": 5, "resume": 2, "email": 1,
    "jd": 2, "criteria": 1, "editing": 4, "resources": 1, "kb": 1, "docs": 1,
}


def _server_reachable() -> bool:
    """GET /health → 200 才算可达;与 test_prompt_consistency 同判据、同 skip 纪律。"""
    try:
        resp = httpx.get(f"{settings.MLFLOW_TRACKING_URI.rstrip('/')}/health", timeout=2.0)
        return resp.status_code == 200
    except Exception:
        return False


class TestCatalogLedger:
    """离线账本:名册、分组派生、白名单字符串三处口径互相钉死(永不跳过)。"""

    def test_roster_matches_catalog_exactly(self):
        """AC1 名册判据:catalog 户头集合与验收盘账逐名相等(含 fragments)。"""
        assert set(PROMPTS) == FULL_ROSTER

    def test_group_counts_match_ledger(self):
        """分组派生账目:每分组户头数与盘点清单一致,总数 35。"""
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
        runbook = (REPO_ROOT / "docs" / "runbook-mlflow.md").read_text(encoding="utf-8")
        assert FULL_GROUPS in env_example, ".env.example 的全量白名单注释与本门失配"
        assert FULL_GROUPS in runbook, "runbook 的 MLFLOW_PROMPTS_GROUPS 与本门失配"


@pytest.mark.skipif("not _server_reachable()", reason="MLflow server 不可达:活体盘账跳过(离线账本层仍执行)")
class TestProductionAliasLive:
    """活体审计门:registry 全量户头各有 @production,且指向与 Git 同内容的版本。"""

    def test_registry_roster_equals_catalog(self):
        """无缺、无游离:registry 检索结果与 catalog 名册恰好相等(ADR 0001 单向镜像;
        空壳户头(有名无版)同样视为游离,一并拒绝)。"""
        import mlflow
        import mlflow.genai

        mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
        names = {p.name for p in mlflow.genai.search_prompts()}
        assert names == set(PROMPTS), (
            f"registry 与 catalog 名册不符: 缺 {sorted(set(PROMPTS) - names)} "
            f"游离 {sorted(names - set(PROMPTS))}"
        )

    def test_every_name_has_production_at_catalog_content(self):
        """AC1 判据"各有 @production" + 治理闭环终态:别名可解析、版本==最新版
        (无待晋升滞留)、内容与 Git 事实源同 hash(与一致性门同一把尺子)。"""
        import mlflow
        import mlflow.genai

        mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
        offenders = []
        for name in sorted(PROMPTS):
            try:
                # cache_ttl_seconds=0:旁路 mlflow 内建 PromptCache(别名 60s/版本 ∞),
                # 盘账必须读当前真相——同 runbook §四 T10 节读侧坑 1、p10 脚本 load_fresh。
                prod = mlflow.genai.load_prompt(
                    f"prompts:/{name}@production", cache_ttl_seconds=0
                )
                latest = mlflow.genai.load_prompt(name, cache_ttl_seconds=0)
            except Exception as exc:
                offenders.append(f"{name}: @production 不可解析({type(exc).__name__}: {exc})")
                continue
            if prod is None:
                offenders.append(f"{name}: 无 @production 别名")
            elif int(prod.version) != int(latest.version):
                offenders.append(f"{name}: @production v{prod.version} 落后 latest v{latest.version}")
            elif template_sha256(prod.template) != template_sha256(PROMPTS[name].template):
                offenders.append(f"{name}: @production v{prod.version} 内容与 Git 事实源不符")
        assert not offenders, "@production 盘账异常:\n" + "\n".join("  - " + o for o in offenders)

    def test_consistency_gate_baseline_green(self):
        """AC2 常驻面:全量 35 户 in_sync(与 sync --check 同一实现 run_check)。"""
        from app.prompts.sync import run_check

        findings = run_check()
        offenders = [f for f in findings if f.status != STATUS_IN_SYNC]
        assert len(findings) == len(PROMPTS)
        assert not offenders, "全量体检非绿: " + ", ".join(f.name for f in offenders)
