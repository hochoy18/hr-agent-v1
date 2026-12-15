"""简历预筛闸门与结构化软分接线(票 #40,ADR-0007 / CONTEXT.md「预筛闸门」「软分」)。

匹配链调查结论(票 #40 调查项,ADR-0007「#40 接线纪要」同款):
    - job_requirements 以「JD 生成会话」为锚(链侧 confirmed 落库与 REST 解析都
      写在生成会话的 conversation_id 下);`evaluate_resume` 收到的
      conversation_id 参数是**筛选会话**的,两段式链路里不可靠,不能当资产锚;
    - remote JD 记录自带 conversation_id(存 JD 时 `_save_job_description` 写入)
      —— **主锚 = jd.conversation_id,辅锚 = 请求参数 conversation_id**,取第一
      个能解析出 confirmed 版本的;
    - **无 confirmed → 不筛不评 = 维持现状链**(自由文本 criteria 的 wf3 照跑,
      邮件流/存量 JD 零回退);deprecated 的远端 meta 副本不进闸门——只认
      confirmed 是 ADR-0007 的纪律,副本连"闸门输入"的资格都没有。

闸门纪律(CONTEXT.md「硬条件」):
    - 学历/年限/必选技能三类纯 Python 判定,**不新增任何 LLM/Dify 出口**
      (llm_call_whitelist 冻结面,本票只同步行号);
    - 候选侧事实只能从简历文本正则核验——抽不出即"不可考",
      **不可考一律放行并告警**(宁可不设门槛不误杀);
    - 否决可解释:每条命中产出一条 veto {field, required, found, reason},
      落库 status=rejected、total_score=0,并写进返回值供批筛链展示。

软分接线:过闸幸存者用 confirmed 的权重/技能推导结构化评分维度
(`build_scoring_dimensions`),经宿主 `resume.evaluate_model_structured` 渲染成
wf3 query;remote `scoring_criteria` 的 `scoring_dimensions/criteria_data` 空壳
槽由服务层回填(复用既有 REST 通道,零新增出口)。wf4 的「jd」输入换成
confirmed JSON 载荷(`render_interview_requirement_payload`),下游不再重读 JD
文案;面试后分析(wf5 链)按既有裁定**不做人岗匹配,不动**。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.services.job_requirement_service import JobRequirementService, RequirementRecord
from app.services.requirement_parser import (
    DEGREE_FLOOR_ORDER,
    _DEGREE_SYNONYMS,
    merge_weights,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 候选事实抽取(纯函数;抽不出=不可考,由 prescreen 放行并告警)
# ---------------------------------------------------------------------------

# 候选学历档序:在 DEGREE_FLOOR_ORDER(门槛序)之下补中专/中技/高中三档,
# 供"低于门槛"判定;序外值不计入(与 derive_min_degree 的域外透传对称)。
# 0~3 档从 DEGREE_FLOOR_ORDER **派生**(枚举位即档序)——两文件手抄序表一旦
# 漂移就是整条学历线的误判源,单一事实源不复制。
_CANDIDATE_DEGREE_RANK: Dict[str, int] = {
    "中专": -2,
    "中技": -2,
    "高中": -2,
    **{d: i for i, d in enumerate(DEGREE_FLOOR_ORDER)},
}

# 年限声明:"N年"/"N.M年",至多两位数(四位年份 2021年 天然排除),
# 后接数字(如「26年7月」的短年份写法)排除——宁可漏判不误杀,
# 漏判的后果只是高估年限走软分。
_YEARS_CLAIM_RE = re.compile(r"(?<!\d)(\d{1,2}(?:\.\d+)?)\s*年(?!\s*\d)")


@dataclass(frozen=True)
class CandidateFacts:
    """简历文本可核验事实;None 即「不可考」,绝不拿默认值冒充。"""

    degree_rank: Optional[int]
    degree_text: Optional[str]
    years_max: Optional[float]
    # True=命中 / False=简历未出现 / None=不可考(短名不做子串判定)
    skill_hits: Dict[str, Optional[bool]]


def extract_candidate_facts(resume_text: str) -> CandidateFacts:
    """从简历原文抽:最高学历档、最大年限声明、(prescreen 时传入的)技能命中。

    - 学历:同义词归位后取文中**出现过的最高档**——简历通常自述最高学历,
      多档并存("大专…本科"专升本轨迹)取高档对候选人有利(宁不误杀);
    - 年限:全部 "N年" 声明取最大值;"3年经验""5年以上"皆可考,中文数字
      ("三年")不可考→ None(漏判只是放行走软分);
    - skill_hits 留空,由 prescreen 按 fields 的必选清单逐个算(命中=小写
      子串包含;不识别别名——"K8s"≠"Kubernetes" 判未出现即否决,这是票载
      「必选技能一票否决」+纯 Python 判定的已知边界,确认环节须写全名,
      wf3 维度 desc 同源兜底)。
    """
    text = resume_text or ""
    normalized = text
    for token, canonical in _DEGREE_SYNONYMS.items():
        normalized = normalized.replace(token, canonical)

    best_rank: Optional[int] = None
    best_degree: Optional[str] = None
    for degree, rank in _CANDIDATE_DEGREE_RANK.items():
        if degree in normalized and (best_rank is None or rank > best_rank):
            best_rank, best_degree = rank, degree

    year_claims = [float(m.group(1)) for m in _YEARS_CLAIM_RE.finditer(normalized)]
    return CandidateFacts(
        degree_rank=best_rank,
        degree_text=best_degree,
        years_max=max(year_claims) if year_claims else None,
        skill_hits={},
    )


# ---------------------------------------------------------------------------
# 预筛闸门
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PrescreenOutcome:
    """闸门判定:passed=False 时 vetoes 至少一条;warnings 解释"缺字段/不可考"。"""

    passed: bool
    vetoes: Tuple[Dict[str, Any], ...] = ()
    warnings: Tuple[str, ...] = ()


def required_skills(fields: Dict[str, Any]) -> List[str]:
    """confirmed 的必选技能名单(skills_detail.required=True 唯一来源)。

    旧 wire 键 skills=名字数组、无硬/软语义,#39 纪律「不可考数据永不冒充
    硬条件」——skills_detail 缺失时技能线不设闸(调用方记告警)。
    """
    names: List[str] = []
    for item in fields.get("skills_detail") or []:
        if not isinstance(item, dict) or not item.get("required"):
            continue
        name = str(item.get("name") or "").strip()
        if name:
            names.append(name)
    return names


def prescreen(fields: Dict[str, Any], facts: CandidateFacts) -> PrescreenOutcome:
    """硬条件判定:学历/年限/必选技能,任一命中即一票否决(CONTEXT.md「硬条件」)。

    缺字段语义(票载验收第三类):confirmed 里没有 min_degree/min_years/
    必选技能 → 对应线**放行并告警**,闸门不因需求不完整而伤人。
    """
    vetoes: List[Dict[str, Any]] = []
    warnings: List[str] = []

    # --- 学历线 ---
    min_degree = fields.get("min_degree")
    if not min_degree:
        warnings.append("confirmed 无 min_degree：学历线不设门槛，放行")
    elif min_degree not in DEGREE_FLOOR_ORDER:
        warnings.append(f"confirmed min_degree「{min_degree}」不在学历序内：学历线放行")
    elif facts.degree_rank is None:
        warnings.append("简历不可考学历：学历线放行（宁不误杀）")
    elif facts.degree_rank < DEGREE_FLOOR_ORDER.index(min_degree):
        vetoes.append({
            "field": "min_degree",
            "required": f"最低「{min_degree}」",
            "found": facts.degree_text or "未识别",
            "reason": f"候选人最高学历「{facts.degree_text or '未识别'}」低于要求的最低档「{min_degree}」",
        })

    # --- 年限线 ---
    min_years = fields.get("min_years")
    if min_years is None:
        warnings.append("confirmed 无 min_years：年限线不设门槛，放行")
    elif facts.years_max is None:
        warnings.append("简历不可考工作年限：年限线放行（宁不误杀）")
    else:
        try:
            floor = float(min_years)
        except (TypeError, ValueError):
            # 需求侧坏值(如 "3-5年"):不可考→放行,闸门不因需求不完整而伤人
            # (与学历线「不在序内放行」同口径;绝不让异常逸出成整次评估失败)
            warnings.append(f"confirmed min_years「{min_years}」非数字：年限线放行")
        else:
            if facts.years_max + 1e-9 < floor:
                vetoes.append({
                    "field": "min_years",
                    "required": f"至少 {min_years} 年",
                    "found": f"{facts.years_max:g} 年",
                    "reason": f"简历自述最高 {facts.years_max:g} 年经验，低于要求的 {min_years} 年",
                })

    # --- 必选技能线 ---
    required = required_skills(fields)
    if not required:
        warnings.append("confirmed 无必选技能（skills_detail 空或全软）：技能线不设门槛，放行")
    elif facts.skill_hits:
        # False=核验过但未出现→否决;None/缺席=不可考→放行并告警(宁不误杀)
        missing = [name for name in required if facts.skill_hits.get(name) is False]
        untestable = [name for name in required if facts.skill_hits.get(name) is None]
        for name in missing:
            vetoes.append({
                "field": "skills",
                "required": f"必选技能「{name}」",
                "found": "简历未出现",
                "reason": f"必选技能「{name}」未在简历中出现",
            })
        if untestable:
            warnings.append(
                f"必选技能「{'、'.join(untestable)}」不可考(短名不做子串判定):技能线放行(宁不误杀)"
            )
    else:
        warnings.append("候选侧技能命中未预计算（skill_hits 空）：技能线放行")

    return PrescreenOutcome(passed=not vetoes, vetoes=tuple(vetoes), warnings=tuple(warnings))


def match_required_skills(resume_text: str, fields: Dict[str, Any]) -> Dict[str, Optional[bool]]:
    """必选技能命中表:True=出现 / False=未出现 / None=不可考。

    - prescreen 消费它填 skill_hits——命中=大小写不敏感的子串包含,未出现=否决
      (必选技能一票否决是票 #40 的闸门语义);
    - 不识别别名("K8s"≠"Kubernetes")是子串判定的已知边界,确认环节应写全名
      (wf3 维度 desc 同源列出技能名,软分侧兜底);
    - 短名(<2 字符)单字母既会命中一切也漏判一切,核验不成立——记 None=不可考,
      prescreen 放行并告警(宁不误杀),不得当成"未出现"否决。
    """
    text_lower = (resume_text or "").lower()
    hits: Dict[str, Optional[bool]] = {}
    for name in required_skills(fields):
        if len(name) < 2:
            hits[name] = None
        else:
            hits[name] = name.lower() in text_lower
    return hits


# ---------------------------------------------------------------------------
# 确认版本解析(匹配链:主锚 jd.conversation_id → 辅锚 请求 conversation_id)
# ---------------------------------------------------------------------------


async def resolve_confirmed_for_jd(
    db: Any,
    jd: Any,
    request_conversation_id: Optional[str] = None,
) -> Optional[RequirementRecord]:
    """按锚点链取 job_requirements 最新 confirmed;取不到一律 None=闸门关闭。

    读口只走 `JobRequirementService.resolve_for_downstream`(只认 confirmed),
    **不消费 deprecated 远端 meta 副本**——ADR-0007:闸门/软分只读 confirmed。
    任何异常(库失联/坏行)按「无 confirmed」处理并 WARNING:记账层故障不得
    阻断评估链(零回退)。
    """
    if db is None:
        return None
    anchors: List[str] = []
    for candidate in (getattr(jd, "conversation_id", None), request_conversation_id):
        value = str(candidate).strip() if candidate else ""
        if value and value not in anchors:
            anchors.append(value)
    for conversation_id in anchors:
        try:
            record = await JobRequirementService(db).resolve_for_downstream(conversation_id)
        except Exception as exc:
            logger.warning(
                "confirmed 版本读取失败，按无 confirmed 处理（闸门关闭）: conv=%s (%s: %s)",
                conversation_id, type(exc).__name__, exc,
            )
            continue
        if record is not None:
            return record
    return None


# ---------------------------------------------------------------------------
# 软分:结构化评分维度构建与 wf3 query 渲染
# ---------------------------------------------------------------------------

# 维度命名对齐默认宿主 resume.evaluate_model 的维度语感(_parse_ai_response 不
# 校验维度名,镜像用例的 expected_keywords 按此钉)。
_DIMENSION_LABELS: Dict[str, str] = {
    "skills": "技能匹配度",
    "experience": "工作经验匹配度",
    "education": "学历匹配度",
    "additional": "附加要求匹配度",
}


def build_scoring_dimensions(fields: Dict[str, Any]) -> List[Dict[str, Any]]:
    """从 confirmed 推导软分维度:max=weights,desc=可核验的需求文本。

    - 四条维度恒在(权重表四键,merge_weights 兜默认)——wf2 镜像规则同款
      "≥4 维度给分值"的形状;
    - desc 里必选技能标注「必选」字样——宿主模板第 2 条评分要求按此核验;
    - 硬条件(min_degree/min_years)同步写进 desc:过闸者已在硬条件线上有了
      结论,软分再按贴合度拉开差距(闸门管生死,软分管排序)。
    """
    weights = merge_weights(fields.get("weights"))
    items = [
        i for i in (fields.get("skills_detail") or [])
        if isinstance(i, dict) and str(i.get("name") or "").strip()
    ]
    required = [str(i["name"]).strip() for i in items if i.get("required")]
    soft = [str(i["name"]).strip() for i in items if not i.get("required")]

    skill_parts = []
    if required:
        skill_parts.append("必选：" + "、".join(required))
    if soft:
        skill_parts.append("加分：" + "、".join(soft))

    experience = str(fields.get("experience") or "").strip()
    education = str(fields.get("education") or "").strip()
    min_degree = str(fields.get("min_degree") or "").strip()
    min_years = fields.get("min_years")
    additional = str(fields.get("additional_requirements") or "").strip()
    benefits = [str(b).strip() for b in (fields.get("benefits") or []) if str(b).strip()]

    additional_parts = []
    if additional:
        additional_parts.append(f"额外要求：{additional}")
    if benefits:
        additional_parts.append(f"福利加分项：{'、'.join(benefits)}")

    dims: List[Dict[str, Any]] = [
        {
            "key": "skills",
            "name": _DIMENSION_LABELS["skills"],
            "max": weights["skills"],
            "desc": "；".join(skill_parts) if skill_parts
            else "confirmed 未列技能要求，按岗位相关性评分",
        },
        {
            "key": "experience",
            "name": _DIMENSION_LABELS["experience"],
            "max": weights["experience"],
            "desc": (experience or "经验要求未明确")
            + (f"（最低 {min_years} 年）" if min_years is not None else ""),
        },
        {
            "key": "education",
            "name": _DIMENSION_LABELS["education"],
            "max": weights["education"],
            "desc": (education or "学历要求未明确")
            + (f"（最低 {min_degree}）" if min_degree else ""),
        },
        {
            "key": "additional",
            "name": _DIMENSION_LABELS["additional"],
            "max": weights["additional"],
            "desc": "；".join(additional_parts) or "无特殊附加要求，按岗位整体契合度评分",
        },
    ]
    return dims


def render_scoring_dimensions_query(dims: Sequence[Dict[str, Any]]) -> str:
    """维度 → wf3 结构化 query(宿主 resume.evaluate_model_structured + 数据块)。"""
    from app.prompts.resume import build_evaluate_model_structured_query

    return build_evaluate_model_structured_query(dims)


# ---------------------------------------------------------------------------
# wf4:确认版本 JSON 载荷(下游不再重读 JD 文案)
# ---------------------------------------------------------------------------

# 载荷键序=确认版本可读面;旧 skills 名字数组与 skills_detail 同值冗余,不进载荷。
_INTERVIEW_PAYLOAD_KEYS = [
    "job_title",
    "department",
    "location",
    "salary",
    "experience",
    "education",
    "job_type",
    "skills_detail",
    "benefits",
    "additional_requirements",
    "min_degree",
    "min_years",
    "weights",
]


def render_interview_requirement_payload(fields: Dict[str, Any], version: Optional[int]) -> str:
    """confirmed 字段 → wf4「jd」输入文本(标注版本号;必选技能语义显式声明)。

    票载④边界:本载荷**不引入人岗匹配话术**——面试后分析维持"不做人岗
    匹配"的既有裁定,大纲环节同样只呈现需求事实,不做匹配结论。
    """
    payload = {}
    for key in _INTERVIEW_PAYLOAD_KEYS:
        value = fields.get(key)
        if value is None or value == [] or value == {} or value == "":
            continue
        payload[key] = value
    version_tag = f"v{version}" if version is not None else "未资产化副本"
    header = (
        f"【招聘需求（HR 已确认 {version_tag}，结构化 JSON）】\n"
        "skills_detail 中 required=true 为必选技能，大纲须覆盖对这些技能的考察；"
        "min_degree/min_years 为已确认的最低门槛。"
    )
    return header + "\n" + json.dumps(payload, ensure_ascii=False, indent=2)


async def interview_jd_input(
    db: Any,
    jd: Any,
    conversation_id: Optional[str],
    fallback_content: str,
) -> str:
    """wf4「jd」输入的取数口:有 confirmed 给 JSON 载荷,否则回退 JD 文案。"""
    record = await resolve_confirmed_for_jd(db, jd, conversation_id)
    if record is None:
        return fallback_content
    return render_interview_requirement_payload(record.fields, record.version)
